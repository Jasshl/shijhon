"""Units: per-client bursts, the library-artist index, saved discographies."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import anyio
import pytest

from shijhon.catalog.model import (
    CatalogRef,
    CatalogRelease,
    CatalogTrack,
    ReleaseKind,
    release_data,
    release_from_data,
)
from shijhon.navidrome.client import NavidromeError
from shijhon.store import Store
from shijhon.views.bursts import Burst, Bursts
from shijhon.views.discographies import STALE_REMAKE_SECONDS, Discographies
from shijhon.views.library_artists import LibraryArtists


def test_a_burst_starts_once_and_ends_after_the_pause() -> None:
    now = [0.0]
    bursts = Bursts(3, 10.0, pause_seconds=30.0, clock=lambda: now[0])
    one = ("user", "app")
    assert [bursts.note(one, w) for w in ("a", "b", "a")] == [Burst.NO] * 3  # "a" twice
    assert bursts.note(one, "c") is Burst.STARTED
    assert bursts.note(one, "d") is Burst.GOING_ON
    assert bursts.note(("user", "other app"), "e") is Burst.NO  # per client
    now[0] = 25.0  # the window is over, the pause is not
    assert bursts.bursting(one) and bursts.note(one, "f") is Burst.GOING_ON
    now[0] = 41.0
    assert not bursts.bursting(one)
    assert bursts.note(one, "g") is Burst.NO


def test_without_a_pause_a_burst_lasts_a_window() -> None:
    now = [0.0]
    bursts = Bursts(2, 10.0, clock=lambda: now[0])
    one = ("user", "app")
    bursts.note(one, "a")
    assert bursts.note(one, "b") is Burst.STARTED
    now[0] = 9.0
    assert bursts.bursting(one)
    now[0] = 10.5
    assert not bursts.bursting(one)  # not stuck after the client went quiet


class FakeNavidrome:
    def __init__(self, artists: list[dict[str, Any]]) -> None:
        self.artists = artists
        self.calls: list[list[tuple[str, str]]] = []
        self.gate: anyio.Event | None = None
        self.failing = False

    async def subsonic(self, method: str, params: Any = ()) -> dict[str, Any]:
        assert method == "getArtists"
        self.calls.append(list(params))
        if self.gate is not None:
            await self.gate.wait()
        if self.failing:
            raise NavidromeError("getArtists: down")
        return {"artists": {"index": [{"name": "X", "artist": list(self.artists)}]}}


def index(navidrome: FakeNavidrome, **kwargs: Any) -> LibraryArtists:
    return LibraryArtists(navidrome, library_id=3, **kwargs)  # type: ignore[arg-type]


@pytest.mark.anyio
async def test_the_library_artist_index() -> None:
    navidrome = FakeNavidrome(
        [
            {"id": "a1", "name": "Mara Vance", "albumCount": 2, "starred": "2026-01-01"},
            {"id": "b1", "name": "Twin"},
            {"id": "b2", "name": "TWIN"},  # the same folded name: ambiguous
        ]
    )
    artists = index(navidrome)
    assert await artists.ids() == {"maravance": "a1"}
    entry = (await artists.entries())["maravance"]
    assert entry == {"id": "a1", "name": "Mara Vance", "albumCount": 2}  # no per-user fields
    assert navidrome.calls == [[("musicFolderId", "3")]]  # Shijhon's library only
    await artists.ids()
    assert len(navidrome.calls) == 1  # kept
    artists.forget()
    navidrome.artists.append({"id": "c1", "name": "New Artist"})
    assert "newartist" in await artists.ids()


@pytest.mark.anyio
async def test_a_commit_during_a_fetch_is_not_lost() -> None:
    navidrome = FakeNavidrome([{"id": "a1", "name": "Old"}])
    artists = index(navidrome)
    navidrome.gate = anyio.Event()
    async with anyio.create_task_group() as tg:
        tg.start_soon(artists.ids)
        await anyio.sleep(0.01)
        artists.forget()  # a commit while getArtists is on its way
        navidrome.artists.append({"id": "n1", "name": "New"})
        navidrome.gate.set()
    navidrome.gate = None
    assert "new" in await artists.ids()  # fetched again, not kept for the TTL


@pytest.mark.anyio
async def test_an_old_index_answers_while_a_new_one_is_fetched() -> None:
    now = [0.0]
    navidrome = FakeNavidrome([{"id": "a1", "name": "First"}])
    started: list[Any] = []
    artists = index(navidrome, ttl=10.0, clock=lambda: now[0], spawn=started.append)
    assert await artists.ids() == {"first": "a1"}
    now[0] = 11.0
    navidrome.artists = [{"id": "b1", "name": "Second"}]
    assert await artists.ids() == {"first": "a1"}  # at once, from the old index
    assert len(started) == 1
    await started[0]()
    assert await artists.ids() == {"second": "b1"}
    navidrome.failing = True
    artists.forget()
    await artists._refresh()
    assert await artists.ids() == {"second": "b1"}  # Navidrome failed: the last index


def release_with_tracks() -> CatalogRelease:
    ref = CatalogRef("demo", "1")
    track = CatalogTrack(
        CatalogRef("demo", "11"),
        "Song",
        "Mara Vance feat. Guest",
        200_500,
        disc=2,
        number=3,
        isrc="ZZ0000000001",
        explicit=True,
        album=ref,
        artists=("Mara Vance", "Guest"),
        artist_refs=(CatalogRef("demo", "7"),),
        genres=("Pop",),
    )
    return CatalogRelease(
        ref,
        "Album",
        "Mara Vance",
        ReleaseKind.EP,
        "2020-01-02",
        tracks=(track,),
        clean=True,
        track_count=1,
        artist_refs=(CatalogRef("demo", "7"),),
        artwork_template="https://example.invalid/{w}x{h}.jpg",
    )


def test_releases_survive_a_round_trip() -> None:
    release = release_with_tracks()
    assert release_from_data(release_data(release)) == release


@pytest.mark.anyio
async def test_saved_discographies(tmp_path: Path) -> None:
    store = await Store.open(tmp_path / "db.sqlite3")
    now = [1000.0]
    saved = Discographies(store, max_age_seconds=60.0, clock=lambda: now[0])
    try:
        assert await saved.get("k") is None
        await saved.save("k", (release_with_tracks(),))
        found = await saved.get("k")
        assert found is not None and found.fresh and found.releases == (release_with_tracks(),)
        now[0] += 61.0
        old = await saved.get("k")
        assert old is not None and not old.fresh
        await store.execute("UPDATE discographies SET releases = '[{\"x\": 1}]'")
        assert await saved.get("k") is None  # unreadable: as if not saved
    finally:
        await store.close()


@pytest.mark.anyio
async def test_radio_lists_have_their_own_age(tmp_path: Path) -> None:
    """The lists of radios and similar artists (keys with ``:radio:``) are refreshed after
    ``[search] radio_max_age_days``; discographies and top songs after their own age."""
    store = await Store.open(tmp_path / "db.sqlite3")
    now = [1000.0]
    saved = Discographies(
        store, max_age_seconds=7 * 86400, radio_max_age_seconds=86400, clock=lambda: now[0]
    )
    song = release_with_tracks().tracks[0]
    keys = {
        "demo.xx:radio:song:demo:1": True,  # a song's radio
        "demo.xx:radio:artist:someone": True,  # an artist's and an album's
        "demo.xx:radio:named:someone:a song": True,  # a library song's
        "demo.xx:top:artist:demo:ar1": False,  # top songs
        "radio:top:artist:radio:ar1": False,  # ... of a catalog named "radio"
    }
    try:
        for key in keys:
            await saved.save_songs(key, (song,))
        await saved.save_artists("demo.xx:radio:similar:someone", (("Other", None),))
        await saved.save("demo.xx:discography:ar1", (release_with_tracks(),))
        now[0] += 86400 + 1  # a day later: the radios' lists are old, the rest is not
        for key, radio in keys.items():
            found = await saved.get_songs(key)
            assert found is not None and found.fresh is not radio, key
        similar = await saved.get_artists("demo.xx:radio:similar:someone")
        assert similar is not None and not similar.fresh
        discography = await saved.get("demo.xx:discography:ar1")
        assert discography is not None and discography.fresh
        now[0] += 6 * 86400  # a week: everything is
        top = await saved.get_songs("demo.xx:top:artist:demo:ar1")
        assert top is not None and not top.fresh
    finally:
        await store.close()


@pytest.mark.anyio
async def test_a_stale_radio_list_is_shown_and_made_again_once_half_an_hour_old(
    tmp_path: Path,
) -> None:
    """A radio list saved ``stale`` (lookups left out while the catalog was busy, failing or
    rate limited) is shown, and made again once it is ``STALE_REMAKE_SECONDS`` old, not on
    its next request; an empty one is still never saved. A radio age shorter than that is
    the list's age as for any other."""
    store = await Store.open(tmp_path / "db.sqlite3")
    now = [1000.0]
    saved = Discographies(
        store, max_age_seconds=7 * 86400, radio_max_age_seconds=86400, clock=lambda: now[0]
    )
    song = release_with_tracks().tracks[0]
    try:
        await saved.save_songs("demo.xx:radio:song:demo:1", (song,), stale=True)
        await saved.save_artists("demo.xx:radio:similar:someone", (("Other", None),), stale=True)
        found = await saved.get_songs("demo.xx:radio:song:demo:1")
        assert found is not None and found.songs == (song,) and found.fresh
        now[0] += STALE_REMAKE_SECONDS - 1
        found = await saved.get_songs("demo.xx:radio:song:demo:1")
        assert found is not None and found.fresh
        now[0] += 1
        found = await saved.get_songs("demo.xx:radio:song:demo:1")
        assert found is not None and not found.fresh
        similar = await saved.get_artists("demo.xx:radio:similar:someone")
        assert similar is not None and not similar.fresh
        await saved.save_songs("demo.xx:radio:song:demo:2", (), stale=True)
        assert await saved.get_songs("demo.xx:radio:song:demo:2") is None
        saved.radio_max_age = 600.0
        await saved.save_songs("demo.xx:radio:song:demo:3", (song,), stale=True)
        now[0] += 599
        found = await saved.get_songs("demo.xx:radio:song:demo:3")
        assert found is not None and found.fresh
        now[0] += 1
        found = await saved.get_songs("demo.xx:radio:song:demo:3")
        assert found is not None and not found.fresh
    finally:
        await store.close()


@pytest.mark.anyio
@pytest.mark.parametrize("times_out", [False, True])
async def test_first_artist_fetch_honors_backoff_even_without_a_cached_index(
    times_out: bool,
) -> None:
    now = [1.0]
    native = FakeNavidrome([])
    native.failing = True
    if times_out:
        native.gate = anyio.Event()
    artists = index(native, retry_seconds=10, first_wait_seconds=0.01, clock=lambda: now[0])
    assert await artists.entries() == {}
    assert await artists.entries() == {}
    assert len(native.calls) == 1
    # Waiting refreshes also honor the backoff under the lock.
    await artists._refresh()
    assert len(native.calls) == 1
    now[0] = 12.0
    native.gate, native.failing = None, False
    native.artists = [{"id": "recovered", "name": "Glass Orchard"}]
    assert await artists.ids() == {"glassorchard": "recovered"}
    assert len(native.calls) == 2

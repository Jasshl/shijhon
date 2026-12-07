"""Suite I (continued) - the owner's own file of a track a completed album has a stand-in
of, against a real Navidrome.

An album Shijhon completed has placeholders beside the owner's files. When a file of the
owner's joins the album later for one of those tracks, the background check takes out just
that stand-in: its file goes (a targeted scan confirms it), its rows go, the owner's song
becomes the release's song of the track - so nothing adds it again - and its ID is
retired. The rest of the fill, its record and the album's match stay. What a person chose
for the stand-in (a favorite, a playlist entry...) keeps it; another recording of the
title is no reason to take it out; a failure halfway, or a stop, puts it back. (The rules
of releases taken out whole: test_M_cleanup.py, test_I_change_release.py.)
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from shijhon.catalog.model import CatalogRelease
from shijhon.cleanup import SHIJHON_PLAYLIST
from shijhon.fill.fills import FILES_CHANGED, Fills
from shijhon.fill.library_pass import LibraryPass
from shijhon.matching.matcher import Matcher
from tests.acceptance.test_I_change_release import fill_from, match, numbers
from tests.acceptance.test_R_stops import kill_at, restarted
from tests.harness.engine import (
    EDITIONS_ARTIST,
    Editions,
    EngineParts,
    cleanup_for,
    edition,
    engine_for,
    fills_for,
)
from tests.harness.library import Album, Track, frequency_for, tone, write_album
from tests.harness.navidrome import NavidromeInstance


@pytest.fixture(scope="module")
def state(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("stand-in-state")


def song(title: str, number: int, **kwargs: Any) -> Track:
    return Track(f"{title} Song {number}", number, seconds=3, **kwargs)


async def owned_album(nd: NavidromeInstance, title: str, *tracks: Track) -> str:
    write_album(nd.music, Album(EDITIONS_ARTIST, title, tracks))
    nd.scan(full=True)
    albums = nd.client().ok("getAlbumList2", {"type": "alphabeticalByName", "size": 500})
    return next(str(a["id"]) for a in albums["albumList2"]["album"] if a["name"] == title)


def joins(nd: NavidromeInstance, title: str, *tracks: Track) -> None:
    """Files of the owner's join the album (its folder, its album tags)."""
    write_album(nd.music, Album(EDITIONS_ARTIST, title, tracks))
    nd.scan(full=True)


async def stand_ins(parts: EngineParts, release: CatalogRelease) -> dict[int, Any]:
    rows = await parts.store.fetchall(
        "SELECT * FROM placeholders WHERE release_ref = ?", [str(release.ref)]
    )
    return {int(r["track"]): dict(r) for r in rows}


async def link(parts: EngineParts, release: CatalogRelease, number: int) -> Any:
    return await parts.store.fetchone(
        "SELECT song_id, owned FROM track_links WHERE track_ref = ?",
        [str(release.tracks[number - 1].ref)],
    )


async def owned_song(parts: EngineParts, ident: str, title: str) -> str:
    songs = (await parts.engine.owned_album(ident)).songs
    return next(str(s["id"]) for s in songs if s["title"] == title)


async def due_here(fills: Fills, parts: EngineParts, ident: str) -> list[tuple[str, int]]:
    """The background check's stand-ins due, of this test's album (the library has others)."""
    due = await fills.stand_ins_due(await parts.navidrome.album_counts())
    return [item for item in due if item[0] == ident]


async def missing(parts: EngineParts, song_id: str) -> bool:
    found = await parts.navidrome.song(song_id)
    return found is None or bool(found.get("missing"))


def pass_for(parts: EngineParts, fills: Fills, release: CatalogRelease) -> LibraryPass:
    return LibraryPass(
        fills,
        parts.navidrome,
        Matcher(Editions(release)),
        start_seconds=0,  # type: ignore[arg-type]
    )


@pytest.mark.anyio
async def test_an_owned_file_that_joins_a_completed_album_takes_out_only_its_stand_in(
    navidrome: NavidromeInstance, state: Path
) -> None:
    title = "I Stand-in Joined"
    ident = await owned_album(navidrome, title, song(title, 1), song(title, 2))
    release = edition("i-stand-joined", 5, title)
    async with engine_for(navidrome, state) as parts:
        fills = fills_for(parts.engine, parts.store, parts.navidrome, release)
        fills.stand_ins_out = cleanup_for(parts.engine, navidrome, state, fills).take_out_stand_in
        await fill_from(fills, ident, release)
        before = await stand_ins(parts, release)
        assert sorted(before) == [3, 4, 5]
        background = pass_for(parts, fills, release)
        await background.run_once()  # (nothing joined yet: nothing changes)
        assert await stand_ins(parts, release) == before

        joins(navidrome, title, song(title, 3))
        own = await owned_song(parts, ident, f"{title} Song 3")
        assert await numbers(parts, ident) == [1, 2, 3, 3, 4, 5]
        await background.run_once()

        after = await stand_ins(parts, release)
        assert after == {n: before[n] for n in (4, 5)}  # the others as they were
        old = str(before[3]["song_id"])
        assert not parts.layout.absolute(str(before[3]["path"])).exists()
        assert await missing(parts, old)
        assert await numbers(parts, ident) == [1, 2, 3, 4, 5]
        found = await link(parts, release, 3)
        assert (found["song_id"], found["owned"]) == (own, 1)
        decided = await match(parts, ident)
        assert (decided["outcome"], decided["release_ref"]) == ("filled", str(release.ref))
        counted = await parts.store.fetchone(
            "SELECT owned_songs FROM album_matches WHERE album_id = ?", [ident]
        )
        assert counted["owned_songs"] == 3
        record = await parts.store.fetchone(
            "SELECT * FROM releases WHERE ref = ?", [str(release.ref)]
        )
        assert record is not None and record["removing_at"] is None
        assert await fills.replacements._state(old) == "gone"  # a use: "not found"

        # Nothing adds the track again: a later use, the release's next write, the next pass.
        assert await fills.fill_album(ident, "a later use") is None
        await parts.engine.materialize(release, owned_album_id=ident, links={})
        assert await due_here(fills, parts, ident) == []
        await background.run_once()
        assert await numbers(parts, ident) == [1, 2, 3, 4, 5]
        assert await stand_ins(parts, release) == after


@pytest.mark.anyio
async def test_a_stand_in_someone_chose_stays(navidrome: NavidromeInstance, state: Path) -> None:
    title = "I Stand-in Chosen"
    ident = await owned_album(navidrome, title, song(title, 1))
    release = edition("i-stand-chosen", 5, title)
    async with engine_for(navidrome, state) as parts:
        fills = fills_for(parts.engine, parts.store, parts.navidrome, release)
        fills.stand_ins_out = cleanup_for(parts.engine, navidrome, state, fills).take_out_stand_in
        await fill_from(fills, ident, release)
        before = await stand_ins(parts, release)
        client = navidrome.client()
        client.ok("star", {"id": before[2]["song_id"]})
        client.ok("createPlaylist", {"name": "I Stand-in Mine", "songId": before[3]["song_id"]})
        shijhon = client.ok(
            "createPlaylist", {"name": "I Stand-in Shijhon's", "songId": before[4]["song_id"]}
        )
        await parts.store.execute(
            "INSERT INTO playlist_owners (id, username, connection, generation)"
            " VALUES ('owner-1', 'admin', '{}', 'g') ON CONFLICT DO NOTHING"
        )
        await parts.store.execute(
            "INSERT INTO playlist_mixes (id, owner, playlist_id, definition)"
            " VALUES ('mix-1', 'owner-1', ?, '{}')",
            [shijhon["playlist"]["id"]],
        )
        # A play and a play queue entry are no reason to keep it.
        client.ok("scrobble", {"id": before[5]["song_id"], "submission": "true"})
        client.ok("savePlayQueue", {"id": before[5]["song_id"]})
        joins(navidrome, title, *(song(title, n) for n in (2, 3, 4, 5)))
        assert await due_here(fills, parts, ident) == [(ident, 9)]
        assert await fills.owned_stand_ins(ident, songs=9) == 1

        after = await stand_ins(parts, release)
        assert after == {n: before[n] for n in (2, 3, 4)}
        assert await missing(parts, str(before[5]["song_id"]))
        for number in (2, 3, 4):
            found = await link(parts, release, number)
            assert (found["song_id"], found["owned"]) == (before[number]["song_id"], 0)
        # Looked at again a day later (what keeps them may be gone then), not sooner.
        assert await due_here(fills, parts, ident) == []
        now = fills.clock
        fills.clock = lambda: now() + 2 * 86400
        assert await due_here(fills, parts, ident) == [(ident, 9)]


@pytest.mark.anyio
async def test_a_stand_in_in_a_shijhon_playlist_says_so(
    navidrome: NavidromeInstance, state: Path, caplog: pytest.LogCaptureFixture
) -> None:
    title = "I Stand-in Listed"
    ident = await owned_album(navidrome, title, song(title, 1))
    release = edition("i-stand-listed", 2, title)
    async with engine_for(navidrome, state) as parts:
        fills = fills_for(parts.engine, parts.store, parts.navidrome, release)
        fills.stand_ins_out = cleanup_for(parts.engine, navidrome, state, fills).take_out_stand_in
        await fill_from(fills, ident, release)
        before = await stand_ins(parts, release)
        made = navidrome.client().ok(
            "createPlaylist", {"name": "I Stand-in Made", "songId": before[2]["song_id"]}
        )
        await parts.store.execute(
            "INSERT INTO playlist_owners (id, username, connection, generation)"
            " VALUES ('owner-2', 'admin', '{}', 'g') ON CONFLICT DO NOTHING"
        )
        await parts.store.execute(
            "INSERT INTO playlist_mixes (id, owner, playlist_id, definition)"
            " VALUES ('mix-2', 'owner-2', ?, '{}')",
            [made["playlist"]["id"]],
        )
        joins(navidrome, title, song(title, 2))
        with caplog.at_level("INFO"):
            assert await fills.owned_stand_ins(ident) == 0
        assert await stand_ins(parts, release) == before
        assert SHIJHON_PLAYLIST in caplog.text


@pytest.mark.anyio
async def test_an_album_that_needs_a_look_is_left_and_another_catalog_s_fill_is_not(
    navidrome: NavidromeInstance, state: Path
) -> None:
    title = "I Stand-in Scoped"
    ident = await owned_album(navidrome, title, song(title, 1))
    release = edition("i-stand-scoped", 3, title)
    async with engine_for(navidrome, state) as parts:
        fills = fills_for(parts.engine, parts.store, parts.navidrome, release)
        fills.stand_ins_out = cleanup_for(parts.engine, navidrome, state, fills).take_out_stand_in
        await fill_from(fills, ident, release)
        before = await stand_ins(parts, release)
        joins(navidrome, title, song(title, 2))
        await parts.store.execute(
            "UPDATE album_matches SET outcome = 'review', reason = ? WHERE album_id = ?",
            [FILES_CHANGED, ident],
        )
        assert await fills.owned_stand_ins(ident) == 0  # (the administrator's to look at)
        assert await stand_ins(parts, release) == before
        # Filled with another catalog (its match is that one's): known by its release.
        await parts.store.execute("DELETE FROM album_matches WHERE album_id = ?", [ident])
        assert await fills.owned_stand_ins(ident) == 1
        assert await stand_ins(parts, release) == {3: before[3]}


@pytest.mark.anyio
async def test_a_stand_in_s_delivered_audio_goes_with_it_once_nobody_plays_it(
    navidrome: NavidromeInstance, state: Path, tmp_path: Path
) -> None:
    title = "I Stand-in Delivered"
    ident = await owned_album(navidrome, title, song(title, 1))
    release = edition("i-stand-delivered", 3, title)
    async with engine_for(navidrome, state) as parts:
        fills = fills_for(parts.engine, parts.store, parts.navidrome, release)
        fills.stand_ins_out = cleanup_for(parts.engine, navidrome, state, fills).take_out_stand_in
        await fill_from(fills, ident, release)
        before = await stand_ins(parts, release)
        audio = tmp_path / "delivered.m4a"
        audio.write_bytes(tone(frequency_for(title), 3, "m4a").read_bytes())
        delivered = await parts.engine.replace_with_delivered(str(before[2]["song_id"]), audio)
        joins(navidrome, title, song(title, 2))
        assert await fills.owned_stand_ins(ident) == 0  # (just delivered: maybe being played)
        assert (await stand_ins(parts, release))[2]["state"] == "delivered"
        await parts.store.execute(
            "UPDATE placeholders SET delivered_at = 1 WHERE song_id = ?", [before[2]["song_id"]]
        )
        assert await fills.owned_stand_ins(ident) == 1
        assert await stand_ins(parts, release) == {3: before[3]}
        for path in (delivered, str(before[2]["placeholder_path"])):
            assert not parts.layout.absolute(path).exists()
        assert not list(parts.layout.staging.glob("backup-*"))
        assert await numbers(parts, ident) == [1, 2, 3]


@pytest.mark.anyio
async def test_another_recording_of_the_title_leaves_the_stand_in(
    navidrome: NavidromeInstance, state: Path
) -> None:
    title = "I Stand-in Other"
    ident = await owned_album(navidrome, title, song(title, 1))
    release = edition("i-stand-other", 4, title)
    async with engine_for(navidrome, state) as parts:
        fills = fills_for(parts.engine, parts.store, parts.navidrome, release)
        fills.stand_ins_out = cleanup_for(parts.engine, navidrome, state, fills).take_out_stand_in
        await fill_from(fills, ident, release)
        before = await stand_ins(parts, release)
        joins(
            navidrome,
            title,
            Track(f"{title} Song 2 (Remix)", 2, seconds=3),  # another take
            Track(f"{title} Song 3", 3, seconds=12),  # another length
            song(title, 4, isrc="QZZZZ2699999"),  # another ISRC than the catalog's
        )
        assert await fills.owned_stand_ins(ident, songs=7) == 0
        assert await stand_ins(parts, release) == before
        for number in (2, 3, 4):
            assert (await link(parts, release, number))["owned"] == 0
        assert fills._stand_ins[ident][2]  # (nothing that may go later: not looked at again)


@pytest.mark.anyio
async def test_a_removal_that_fails_halfway_is_put_back(
    navidrome: NavidromeInstance, state: Path
) -> None:
    title = "I Stand-in Failed"
    ident = await owned_album(navidrome, title, song(title, 1))
    release = edition("i-stand-failed", 3, title)
    async with engine_for(navidrome, state) as parts:
        fills = fills_for(parts.engine, parts.store, parts.navidrome, release)
        fills.stand_ins_out = cleanup_for(parts.engine, navidrome, state, fills).take_out_stand_in
        await fill_from(fills, ident, release)
        before = await stand_ins(parts, release)
        joins(navidrome, title, song(title, 2))
        own = await owned_song(parts, ident, f"{title} Song 2")

        async def fail(step: str) -> None:
            if step == "stand-in taken out":
                raise OSError("a test's failure")

        parts.engine.step = fail
        assert await fills.owned_stand_ins(ident) == 0
        parts.engine.step = None
        assert await stand_ins(parts, release) == before
        back = str(before[2]["song_id"])
        assert parts.layout.absolute(str(before[2]["path"])).exists()
        assert not await missing(parts, back)  # the same song ID, present again
        assert (await link(parts, release, 2))["owned"] == 0
        record = await parts.store.fetchone(
            "SELECT removing_at FROM releases WHERE ref = ?", [str(release.ref)]
        )
        assert record["removing_at"] is None
        assert await fills.replacements._state(back) == "song"
        assert await numbers(parts, ident) == [1, 2, 2, 3]
        # Tried again, it goes.
        assert await fills.owned_stand_ins(ident) == 1
        assert sorted(await stand_ins(parts, release)) == [3]
        assert (await link(parts, release, 2))["song_id"] == own


@pytest.mark.anyio
@pytest.mark.parametrize("step", ["stand-in taken out", "stand-in removed"])
async def test_a_removal_killed_at_any_step_is_put_right(
    navidrome: NavidromeInstance, state: Path, step: str
) -> None:
    title = f"I Stand-in Killed {step}"
    key = f"i-stand-killed-{step.split()[-1]}"
    ident = await owned_album(navidrome, title, song(title, 1))
    release = edition(key, 3, title)
    async with engine_for(navidrome, state) as parts:
        fills = fills_for(parts.engine, parts.store, parts.navidrome, release)
        await fill_from(fills, ident, release)
        before = await stand_ins(parts, release)
        joins(navidrome, title, song(title, 2))
        own = await owned_song(parts, ident, f"{title} Song 2")
    await kill_at(
        navidrome,
        state,
        step,
        action="stand_in",
        album=ident,
        title=title,
        key=key,
        count=3,
        navidrome_db=str(navidrome.data / "navidrome.db"),
    )
    async with restarted(navidrome, state) as parts:
        record = await parts.store.fetchone(
            "SELECT removing_at FROM releases WHERE ref = ?", [str(release.ref)]
        )
        assert record["removing_at"] is None
        rows = await stand_ins(parts, release)
        if step == "stand-in taken out":  # put back, as it was
            assert rows == before
            assert parts.layout.absolute(str(before[2]["path"])).exists()
            assert not await missing(parts, str(before[2]["song_id"]))
            assert (await link(parts, release, 2))["owned"] == 0
        else:  # taken out for good
            assert rows == {3: before[3]}
            assert not parts.layout.absolute(str(before[2]["path"])).exists()
            assert await missing(parts, str(before[2]["song_id"]))
            assert (await link(parts, release, 2))["song_id"] == own
        fills = fills_for(parts.engine, parts.store, parts.navidrome, release)
        fills.stand_ins_out = cleanup_for(parts.engine, navidrome, state, fills).take_out_stand_in
        await fills.owned_stand_ins(ident)
        assert await stand_ins(parts, release) == {3: before[3]}
        assert await numbers(parts, ident) == [1, 2, 3]

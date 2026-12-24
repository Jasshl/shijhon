"""Each person's listening logs (``taste/logs.py``), as apps' requests through Shijhon
fill them with a real Navidrome: a "now playing" report and a playback report that a
song plays, a submitted play and a playback report Navidrome counted as a play, and a
rating Navidrome accepted - each for the account that sent it, with the app's name, and
none for a rating Navidrome refused; and a radio's catalog song and its play as one
song."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from shijhon.taste import Taste
from shijhon.taste.logs import Exposure
from tests.conftest import NavidromeFactory
from tests.harness.collection import prepare_collection
from tests.harness.dashboard import Browser
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.library import Album, Track, write_album
from tests.harness.navidrome import ADMIN_PASSWORD, ADMIN_USER
from tests.harness.replay import Replay, fixture

APP = "TasteApp"
ALBUM = Album("Halden Row", "Salt Meridian", (Track("Low Tide", 1), Track("Far Shore", 2)))


@pytest.fixture(scope="module")
def world(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[tuple[DeliveryWorld, str, list[str]]]:
    nd = navidrome_factory()
    write_album(nd.music, ALBUM)
    nd.scan(full=True)
    with delivery_world(nd, tmp_path_factory.mktemp("taste")) as w:
        owner = prepare_collection(nd, w.server)
        found = nd.client().ok("search3", {"query": "Salt Meridian", "artistCount": 0})
        songs = [s["id"] for s in sorted(found["searchResult3"]["song"], key=lambda s: s["track"])]
        yield w, owner, songs


def taste_of(world: DeliveryWorld) -> Taste:
    taste = world.services.taste
    assert taste is not None
    return taste


def rows(world: DeliveryWorld, sql: str, *params: Any) -> list[tuple[Any, ...]]:
    """What the logs hold once the waiting reports were written."""

    async def read() -> list[tuple[Any, ...]]:
        await taste_of(world).logs.flush()
        return [tuple(r) for r in await world.services.store.fetchall(sql, list(params))]

    return list(world.server.call(read))


def test_reports_that_a_song_plays_are_logged_for_the_account(
    world: tuple[DeliveryWorld, str, list[str]],
) -> None:
    w, owner, (first, second) = world
    app = w.client(client=APP)
    app.ok("scrobble", {"id": first, "submission": "false"})
    report = {"mediaId": second, "mediaType": "song"}
    app.ok("reportPlayback", {**report, "positionMs": "4500", "state": "playing"})
    app.ok("reportPlayback", {**report, "positionMs": "9000", "state": "paused"})
    logged = rows(
        w,
        "SELECT song_id, app, position FROM taste_now_playing WHERE owner_id=? ORDER BY rowid",
        owner,
    )
    assert logged[-2:] == [(first, APP, None), (second, APP, 4.5)]  # (a pause is no report)
    assert rows(w, "SELECT * FROM taste_plays WHERE song_id IN (?, ?)", first, second) == []


def test_a_play_is_logged_once_navidrome_counts_it(
    world: tuple[DeliveryWorld, str, list[str]],
) -> None:
    w, owner, (first, second) = world
    app = w.client(client=APP)
    app.ok("scrobble", {"id": first, "submission": "true", "time": "1700000000000"})
    report = {"mediaId": second, "mediaType": "song"}
    app.ok("reportPlayback", {**report, "positionMs": "0", "state": "starting"})
    app.ok(
        "reportPlayback",
        {**report, "positionMs": "10", "state": "stopped", "ignoreScrobble": "true"},
    )
    app.ok("reportPlayback", {**report, "positionMs": "999999", "state": "stopped"})
    plays = rows(w, "SELECT song_id, played_at, app, via FROM taste_plays WHERE owner_id=?", owner)
    assert (first, 1700000000.0, APP, "scrobble") in plays
    reported = [p for p in plays if p[0] == second]
    assert [(p[2], p[3]) for p in reported] == [(APP, "report")]


def test_a_rating_is_kept_by_what_it_rates(
    world: tuple[DeliveryWorld, str, list[str]],
) -> None:
    w, owner, (first, _) = world
    app = w.client(client=APP)
    # A rating Navidrome refuses is not kept.
    assert app.error_code("setRating", {"id": first, "rating": "9"}) is not None
    assert rows(w, "SELECT * FROM taste_ratings WHERE owner_id=?", owner) == []
    app.ok("setRating", {"id": first, "rating": "1"})
    ratings = rows(w, "SELECT kind, item_id, rating FROM taste_ratings WHERE owner_id=?", owner)
    assert ratings == [("song", first, 1)]
    hidden = w.server.call(lambda: taste_of(w).steering.hidden(owner))
    assert first in hidden.songs  # one star: never suggested, while rating steering is on
    app.ok("setRating", {"id": first, "rating": "0"})  # cleared: kept as cleared
    assert rows(w, "SELECT rating FROM taste_ratings WHERE owner_id=?", owner) == [(0,)]


def test_the_profile_reads_ratings_and_favorites_made_at_navidrome(
    world: tuple[DeliveryWorld, str, list[str]],
) -> None:
    """With the dashboard's saved sign-in, the profile reads the account at Navidrome: its
    favorites, and all of its ratings (songs through an empty search, albums, artists)."""
    w, owner, (first, second) = world
    nd = w.nd.client()
    song = nd.ok("getSong", {"id": second})["song"]
    nd.ok("setRating", {"id": second, "rating": "5"})
    nd.ok("setRating", {"id": song["albumId"], "rating": "4"})
    nd.ok("star", {"id": first})
    browser = Browser(w.server.base_url)
    try:
        assert browser.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
        taste = taste_of(w)

        async def compute() -> Any:
            assert taste.profiles.account is not None
            # (As a week after the last complete read, which a profile computed in the
            # background may just have made.)
            await w.services.store.execute(
                "UPDATE taste_profiles SET ratings_at=NULL WHERE owner_id=?", [owner]
            )
            return await taste.profiles.compute(owner, await taste.profiles.account(owner))

        artists = w.server.call(compute)
    finally:
        browser.close()
        nd.ok("setRating", {"id": second, "rating": "0"})
        nd.ok("setRating", {"id": song["albumId"], "rating": "0"})
        nd.ok("unstar", {"id": first})
    ratings = rows(w, "SELECT kind, item_id, rating FROM taste_ratings WHERE owner_id=?", owner)
    assert {r for r in ratings if r[0] != "song" or r[1] == second} >= {
        ("song", second, 5),
        ("album", song["albumId"], 4),
    }
    halden = artists[song["artistId"]]
    assert halden.name == "Halden Row" and halden.favorites > 0
    assert halden.rating == 1.0 + 0.5  # the song's 5 and the album's 4
    assert "favorited" in halden.reason


@pytest.fixture(scope="module")
def catalog_world(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[tuple[DeliveryWorld, str]]:
    nd = navidrome_factory()
    write_album(nd.music, ALBUM)
    nd.scan(full=True)
    catalog = Replay().catalog()
    with delivery_world(nd, tmp_path_factory.mktemp("taste-catalog"), catalog=catalog) as w:
        yield w, prepare_collection(nd, w.server)


def test_a_radio_s_catalog_song_and_its_play_are_one_song(
    catalog_world: tuple[DeliveryWorld, str],
) -> None:
    """A radio showed a catalog song; the app plays it by that ID, Shijhon gives Navidrome
    the library's song for it: the radio's entry, now by the library's song, counts as
    exposed, and the now-playing log has the library's song too."""
    w, owner = catalog_world
    record = fixture("search-anniversary")
    song = record["body"]["songs"][0]
    shown = f"sh.tr.demo.{song['ref']['id']}"
    taste = taste_of(w)

    async def expose() -> None:
        taste.logs.exposed(owner, "radio", "a-seed", [Exposure(shown, {"position": 0})])
        await taste.logs.flush()

    w.server.call(expose)
    app = w.client(client=APP)
    app.ok("scrobble", {"id": shown, "submission": "false"})
    linked = rows(
        w, "SELECT song_id FROM track_links WHERE track_ref = ?", f"demo:{song['ref']['id']}"
    )
    assert len(linked) == 1
    native = linked[0][0]
    exposure = rows(
        w,
        "SELECT song_id, catalog_id, started_at IS NOT NULL FROM taste_exposures"
        " WHERE owner_id=? AND run='a-seed'",
        owner,
    )
    assert exposure == [(native, shown, 1)]
    playing = rows(w, "SELECT song_id FROM taste_now_playing WHERE owner_id=?", owner)
    assert playing == [(native,)]

    app.ok("scrobble", {"id": shown, "submission": "true"})
    app.ok("setRating", {"id": shown, "rating": "1"})
    assert rows(w, "SELECT song_id FROM taste_plays WHERE owner_id=?", owner) == [(native,)]
    assert rows(w, "SELECT kind, item_id, rating FROM taste_ratings WHERE owner_id=?", owner) == [
        ("song", native, 1)
    ]

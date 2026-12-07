"""Suite I (continued) - first use, and one release filling one album, against a real
Navidrome with the demo catalog's records replayed.

Nothing adds an album's missing songs ahead of its use, however many of its songs are
owned: albums a search, an artist page, a view or the background check shows are matched
and kept as ``deferred`` - a view shows them complete at once and writes nothing - and the
first use of the album or one of its catalog songs (a play's report, a star, a rating of
the album) fills it, without asking the catalog again. Catalog IDs a client kept from the
view keep working after the fill, in any method. That fill is the installation's own: it
never counts against the daily limit of added releases of the account whose use it is.

Owned files of one release can form several albums (for example: one song tagged
"Album", five tagged "Album (Remastered)", one release "Album (Remastered)" in the
catalog). The release fills the album with the closest title and most owned songs,
whatever order they are opened in; the other album's song plays for its track there, and
that album is recorded as its part. Log lines name the album and its owned songs.
"""

from __future__ import annotations

import time
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import anyio
import pytest

from shijhon.fill.fills import IN_LIBRARY, SPLIT, ChoiceRefused, Decision
from shijhon.matching.matcher import confirm
from shijhon.placeholders.daily_cap import MESSAGE, adding_for
from tests.acceptance.test_J_contract import check
from tests.conftest import NavidromeFactory
from tests.harness import xsd
from tests.harness.collection import prepare_collection
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.library import Album, Track, write_album
from tests.harness.logs import collected
from tests.harness.replay import Replay
from tests.harness.subsonic import SubsonicClient

# The one catalog release: "Northern Letters (Remastered)", 17 tracks (demo:900000021).
PART = Album(
    "Neve Ashdown",
    "Northern Letters",
    (Track("Copper Station", 0, seconds=243),),  # no track number, as some real files have none
    recording_date="1962",
)
WHOLE = Album(
    "Neve Ashdown",
    "Northern Letters (Remastered)",
    (
        Track("Crimson Mirrors", 1, seconds=259),
        Track("Open", 2, seconds=181),
        Track("Faded Wolves", 3, seconds=208),
        Track("Open Mirrors", 4, seconds=207),
        Track("Pale Islands", 0, seconds=170),
    ),
    recording_date="1962",
)
# One song of a 19-track soundtrack.
FEW = Album(
    "Uma Okafor",
    "Bright Wolves 2 (Original Motion Picture Soundtrack)",
    (Track("Northern Machines", 11, seconds=84),),
    recording_date="2012",
)
# Three songs of a 14-track album.
ENOUGH = Album(
    "Esme Ashdown",
    "CRIMSON.",
    (
        Track("NORTHERN.", 1, seconds=118),
        Track("AMBER.", 2, seconds=186),
        Track("AMBER. 2", 3, seconds=160),
    ),
    recording_date="2010",
)
# Unknown to the catalog: one song, and one song of a four-track release by its files' track
# total.
LONE = Album("Lone Owner", "Lone Song Album", (Track("Only", 1),))
QUARTER = Album("Quarter Owner", "Quarter Album", (Track("First", 1),), track_total=4)
# One song of a 13-track album each.
SALT = Album("BrokenMeadow", "Salt 2", (Track("Burning Engines", 1, seconds=301),),
             recording_date="1984")  # fmt: skip
IRON = Album("Oren Garrow", "Iron Wolves", (Track("Distant Towers", 1, seconds=274),),
             recording_date="2006")  # fmt: skip
# One song of a 9-track EP, and one of a 14-track album (found by its ISRC).
STONES = Album("Jonah Fairbanks", "wild stones", (Track("FROZEN", 1, seconds=194),),
               recording_date="2010")  # fmt: skip
# One song of a 30-track soundtrack: completed by its own use at the daily cap.
OPEN = Album(
    "Uma Okafor",
    "Open 2 (Original Motion Picture Soundtrack) [Expanded Edition]",
    (Track("Golden Bridges", 1, seconds=235),),
    recording_date="2012",
)
RIVERS = Album("Esme Ashdown", "PALE RIVERS.",
               (Track("NORTHERN.", 14, seconds=118, isrc="ZZ-SHJ-00-00059"),),
               recording_date="2010")  # fmt: skip


def replay_for(editions: int = 1) -> Replay:
    """``editions``: 1, the remaster alone in the catalog; 2, the standard
    "Northern Letters" too."""
    replay = Replay()
    for title in ("northern letters", "northern letters (remastered)"):
        replay.aliases[f"neve ashdown {title}"] = "tender rivers"
    replay.hidden = {"900000001", "900000042"} if editions == 1 else {"900000042"}
    replay.aliases["uma okafor"] = "restless voices"
    replay.aliases[f"uma okafor {FEW.title.lower()}"] = "restless voices"
    replay.aliases[f"uma okafor {OPEN.title.lower()}"] = "restless voices"
    replay.aliases["esme ashdown"] = "bright canyon"
    replay.aliases["esme ashdown crimson."] = "bright canyon"
    for key in ("brokenmeadow", "brokenmeadow salt 2"):
        replay.aliases[key] = "restless islands"
    for key in ("oren garrow", "oren garrow iron wolves"):
        replay.aliases[key] = "crimson towers"
    for key in ("jonah fairbanks", "jonah fairbanks wild stones"):
        replay.aliases[key] = "northern horizon"
    replay.aliases["esme ashdown pale rivers."] = "bright canyon"  # misses: found by ISRC
    return replay


@contextmanager
def world_with(
    factory: NavidromeFactory,
    tmp: Path,
    albums: list[Album],
    replay: Replay,
    **settings: Any,
) -> Iterator[DeliveryWorld]:
    nd = factory()
    for album in albums:
        write_album(nd.music, album)
    nd.scan(full=True)
    nd.wait_artwork()  # (cover IDs settle: answers are compared with Navidrome's)
    fill = {
        "enabled": True,
        "open_budget_seconds": 15,
        "background_pause_seconds": 0,
        "pass_start_seconds": 3600,
        **settings,
    }  # (the background check: run by hand)
    with delivery_world(nd, tmp, catalog=replay.catalog(), fill=fill) as world:
        prepare_collection(nd, world.server)
        yield world


def album_id(world: DeliveryWorld, title: str) -> str:
    found = world.nd.client().ok("search3", {"query": title, "artistCount": 0, "songCount": 0})
    [ident] = [a["id"] for a in found["searchResult3"]["album"] if a["name"] == title]
    return str(ident)


def row(world: DeliveryWorld, ident: str) -> dict[str, Any] | None:
    async def read() -> dict[str, Any] | None:
        found = await world.services.store.fetchone(
            "SELECT outcome, release_ref, reason, owned_songs, release_tracks, plan"
            " FROM album_matches WHERE album_id = ?",
            [ident],
        )
        return dict(found) if found else None

    return world.server.call(read)


def songs(world: DeliveryWorld, ident: str) -> int:
    return int(world.nd.client().ok("getAlbum", {"id": ident})["album"]["songCount"])


def wait_for(world: DeliveryWorld, ident: str, outcome: str) -> dict[str, Any]:
    import time

    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        found = row(world, ident)
        if found is not None and found["outcome"] == outcome:
            return found
        time.sleep(0.1)
    raise AssertionError(f"{ident}: {row(world, ident)}")


def open_album(world: DeliveryWorld, ident: str, client: str) -> None:
    world.client(client=client).ok("getAlbum", {"id": ident})


def check_one_album(world: DeliveryWorld, part: str, whole: str, lines: list[str]) -> None:
    """The release filled the "(Remastered)" album; the one-song album is its part."""
    assert songs(world, whole) == 17 and songs(world, part) == 1
    filled = wait_for(world, whole, "filled")
    assert filled["release_ref"] == "demo:900000021"
    # The part's song is owned too.
    assert (filled["owned_songs"], filled["release_tracks"]) == (6, 17)
    reviewed = wait_for(world, part, "review")
    assert reviewed["reason"].startswith(
        f"part of Neve Ashdown - Northern Letters (Remastered) (album {whole})"
    )
    # The part's song plays for its track in the filled album.
    owned = world.nd.client().ok("getAlbum", {"id": part})["album"]["song"][0]["id"]

    async def backing() -> tuple[str, str | None]:
        found = await world.services.store.fetchone(
            "SELECT song_id, backing_song_id FROM placeholders WHERE title = 'Copper Station'"
        )
        assert found is not None
        return str(found["song_id"]), found["backing_song_id"]

    placeholder, backed_by = world.server.call(backing)
    assert backed_by == owned
    played = world.client().request("stream", {"id": placeholder}).content
    assert played == world.nd.client().request("stream", {"id": owned}).content
    assert any(
        line.startswith("filled Neve Ashdown - Northern Letters (Remastered) (5 owned + 1 from"
                        " another album, of 17) with 12 placeholder(s), 1 playing an owned song"
                        " of another album")
        for line in lines
    )  # fmt: skip
    assert any(
        line.startswith("album is part of another: Neve Ashdown - Northern Letters (1 owned):"
                        " part of Neve Ashdown - Northern Letters (Remastered)")
        for line in lines
    )  # fmt: skip


@pytest.mark.parametrize("editions", [1, 2])
@pytest.mark.parametrize("first", ["part", "whole"])
def test_one_release_fills_one_album_whatever_the_order(
    navidrome_factory: NavidromeFactory, tmp_path: Path, first: str, editions: int
) -> None:
    replay = replay_for(editions)
    with world_with(navidrome_factory, tmp_path, [PART, WHOLE], replay) as world:
        part, whole = album_id(world, PART.title), album_id(world, WHOLE.title)
        order = [part, whole] if first == "part" else [whole, part]
        with collected("shijhon.fill.fills") as lines:
            for n, ident in enumerate(order):  # views: matched, shown complete
                open_album(world, ident, f"viewer-{n}")
            wait_for(world, whole, "deferred")
            assert songs(world, whole) == 5  # nothing written ahead of use
            world.client(client="user").ok("star", {"albumId": whole})  # its first use
            wait_for(world, whole, "filled")
        check_one_album(world, part, whole, lines)
        before = replay.api_requests
        open_album(world, part, "opener-again")  # a part is not matched again
        assert replay.api_requests == before and songs(world, part) == 1


@pytest.fixture(scope="module")
def shared_world(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[tuple[DeliveryWorld, Replay]]:
    replay = replay_for()
    albums = [FEW, ENOUGH, LONE, QUARTER, SALT, IRON, STONES, RIVERS, OPEN]
    with world_with(navidrome_factory, tmp_path_factory.mktemp("first-use"), albums, replay) as w:
        yield w, replay


def test_a_shown_album_is_shown_complete_and_filled_on_first_use(
    shared_world: tuple[DeliveryWorld, Replay],
) -> None:
    world, replay = shared_world
    few = album_id(world, FEW.title)
    world.client(client="searcher").ok("search3", {"query": "uma okafor"})  # shows it
    deferred = wait_for(world, few, "deferred")
    assert (deferred["owned_songs"], deferred["release_tracks"]) == (1, 19)
    assert deferred["reason"] == "1 owned, of 19: shown complete, added when used"
    assert deferred["plan"] and songs(world, few) == 1  # not filled ahead of use
    before = replay.api_requests
    viewer = world.client(client="viewer")
    album = viewer.ok("getAlbum", {"id": few})["album"]
    assert album["songCount"] == len(album["song"]) == 19
    album = viewer.ok("getAlbum", {"id": "sh.al.demo.900000182"})["album"]
    assert album["songCount"] == 19 and len(album["song"]) == 19  # complete at once
    assert check("song", album["song"]) == (1, 18)  # decode like Navidrome's own songs
    check("album", [album])
    # Its directory (the folder methods) is the same album: the same songs, complete.
    for ident in (few, "sh.al.demo.900000182"):
        for fmt in ("json", "xml"):
            if fmt == "json":
                directory = viewer.ok("getMusicDirectory", {"id": ident})["directory"]
                assert directory["child"] == album["song"]
                shown = (directory["id"], directory["songCount"], len(directory["child"]))
            else:
                answer = viewer.request("getMusicDirectory", {"id": ident}, fmt="xml")
                assert xsd.valid(answer.content)
                root = ET.fromstring(answer.content)[0]  # noqa: S314 - test data
                shown = (root.get("id"), int(root.get("songCount") or 0), len(root))
                assert [c.get("id") for c in root] == [s["id"] for s in album["song"]]
            assert shown == (few, 19, 19), (ident, fmt)
    own = world.nd.client().ok("getMusicDirectory", {"id": few})["directory"]
    assert {k: v for k, v in directory.items() if k not in ("child", "songCount")} == {
        k: v for k, v in own.items() if k not in ("child", "songCount")
    }
    assert songs(world, few) == 1 and replay.api_requests == before  # nothing written or asked
    track = next(s for s in album["song"] if s["id"].startswith("sh.tr."))
    with collected("shijhon.fill.fills") as lines:
        viewer.ok("star", {"id": track["id"]})  # the first use
    # Filled from the plan: the only request looks up which release the song is on.
    assert songs(world, few) == 19 and replay.api_requests - before <= 1
    assert (row(world, few) or {}).get("outcome") == "filled"
    assert any(line.endswith("(first use: star)") for line in lines)
    starred = viewer.ok("getStarred2")["starred2"]["song"]
    assert [s["title"] for s in starred] == [track["title"]]
    assert not starred[0]["id"].startswith("sh.")  # on the placeholder


def test_a_catalog_song_s_report_fills_its_album_and_its_id_keeps_working(
    shared_world: tuple[DeliveryWorld, Replay],
) -> None:
    """The catalog album ID opens the owned album; "now playing" of one of the catalog
    songs fills it; the catalog song ID then reaches the placeholder in any method."""
    world, _ = shared_world
    salt = album_id(world, SALT.title)
    viewer = world.client(client="reporter")
    assert viewer.ok("getAlbum", {"id": salt})["album"]["songCount"] == 13  # matched now
    album = viewer.ok("getAlbum", {"id": "sh.al.demo.900000203"})["album"]
    assert album["id"] == salt and album["songCount"] == 13
    assert songs(world, salt) == 1
    track = next(s for s in album["song"] if s["track"] == 5)
    with collected("shijhon.fill.fills") as lines:
        viewer.ok("scrobble", {"id": track["id"], "submission": "false"})
    assert songs(world, salt) == 13
    assert any(line.endswith("(first use: scrobble)") for line in lines)
    native = world.nd.client().ok("getAlbum", {"id": salt})["album"]
    placeholder = next(s["id"] for s in native["song"] if s["track"] == 5)
    playing = viewer.ok("getNowPlaying")["nowPlaying"]["entry"]
    assert [e["id"] for e in playing] == [placeholder]
    radio = world.services.radio
    assert radio is not None
    varied, radio.varied = radio.varied, False  # (two radios compared: in the list's order)
    try:
        for method in ("getSong", "getLyricsBySongId", "getSimilarSongs2"):
            by_catalog = viewer.request(method, {"id": track["id"]}).json()["subsonic-response"]
            by_native = viewer.request(method, {"id": placeholder}).json()["subsonic-response"]
            assert by_catalog == by_native, method
    finally:
        radio.varied = varied


def test_a_rating_of_the_album_itself_fills_it(
    shared_world: tuple[DeliveryWorld, Replay],
) -> None:
    world, _ = shared_world
    iron = album_id(world, IRON.title)
    rater = world.client(client="rater")
    assert rater.ok("getAlbum", {"id": iron})["album"]["songCount"] == 13
    assert rater.ok("getAlbum", {"id": "sh.al.demo.900000296"})["album"]["songCount"] == 13
    assert songs(world, iron) == 1
    with collected("shijhon.fill.fills") as lines:
        rater.ok("setRating", {"id": iron, "rating": "4"})
    assert songs(world, iron) == 13
    assert any(line.endswith("(first use: setRating)") for line in lines)
    assert rater.ok("getAlbum", {"id": iron})["album"]["userRating"] == 4


def test_an_album_owned_mostly_is_not_filled_ahead_of_use_either(
    shared_world: tuple[DeliveryWorld, Replay],
) -> None:
    """There is no fill policy: an album a search shows is matched and shown complete,
    however many of its songs are owned, and nothing is written until its first use."""
    world, _ = shared_world
    enough = album_id(world, ENOUGH.title)
    world.client(client="browser").ok("search3", {"query": "esme ashdown"})  # shows it
    deferred = wait_for(world, enough, "deferred")
    assert (deferred["owned_songs"], deferred["release_tracks"]) == (3, 14)
    fills = world.services.fills
    assert fills is not None
    world.server.call(fills.wait_idle)
    assert songs(world, enough) == 3
    assert world.client(client="browser").ok("getAlbum", {"id": enough})["album"]["songCount"] == 14


def test_a_first_use_at_the_daily_cap_completes_the_album_and_counts_nothing(
    shared_world: tuple[DeliveryWorld, Replay],
) -> None:
    """Completing a person's own album on its first use is the installation's addition
    (owner's decision 2026-11-26): at that account's daily cap on adding, a use of one of
    its catalog songs, or of the album itself, adds the missing songs, and nothing is
    counted for the account; a catalog album of its own is still refused at the cap."""
    world, _ = shared_world
    cap, fills = world.services.daily_cap, world.services.fills
    assert cap is not None and fills is not None
    account = world.nd.create_user("lena", "lena-password")
    lena = SubsonicClient(world.server.base_url, "lena", "lena-password", client="capped")
    enough, opened = album_id(world, ENOUGH.title), album_id(world, OPEN.title)
    assert lena.ok("getAlbum", {"id": enough})["album"]["songCount"] == 14  # shown complete
    wait_for(world, enough, "deferred")
    album = lena.ok("getAlbum", {"id": "sh.al.demo.900000117"})["album"]
    track = next(s for s in album["song"] if s["id"].startswith("sh.tr."))
    single = lena.ok("getAlbum", {"id": "sh.al.demo.900000145"})["album"]["song"][0]["id"]

    async def earlier() -> None:
        await world.services.store.execute(
            "INSERT INTO release_additions (user_id, release_ref, added_at) VALUES (?, ?, ?)",
            [account, "demo:earlier", time.time() - 3600],
        )

    async def counted() -> list[str]:
        rows = await world.services.store.fetchall("SELECT release_ref FROM release_additions")
        return [str(r["release_ref"]) for r in rows]

    async def fill_for_the_account() -> Any:
        assert fills is not None
        with adding_for(account, admin=False):
            return await fills.fill_album(opened, "a test")

    world.server.call(earlier)
    cap.limit = 1
    try:
        lena.ok("star", {"id": track["id"]})  # a catalog song of the album: completed
        assert songs(world, enough) == 14
        assert (row(world, enough) or {}).get("outcome") == "filled"
        assert lena.ok("getAlbum", {"id": opened})["album"]["songCount"] == 30
        wait_for(world, opened, "deferred")
        decision = world.server.call(fill_for_the_account)  # the album's own use
        assert decision is not None and decision.outcome == "filled"
        assert songs(world, opened) == 30
        assert world.server.call(counted) == ["demo:earlier"]  # neither counted
        refused = lena.request("star", {"id": single}).json()["subsonic-response"]
        assert refused["error"] == {"code": 0, "message": MESSAGE}  # an album of its own
        assert world.server.call(counted) == ["demo:earlier"]
    finally:
        cap.limit = 0
        world.server.call(lambda: world.services.store.execute("DELETE FROM release_additions"))
        lena.close()


def test_a_pending_album_s_catalog_ids_show_it_and_the_queue_fills_it_during_a_rest(
    shared_world: tuple[DeliveryWorld, Replay],
) -> None:
    """Before the fill, the release's catalog IDs show the owned album (song, info, cover);
    the saved queue's current song fills it, also while the catalog rests (the plan needs
    no catalog request)."""
    world, _ = shared_world
    stones = album_id(world, STONES.title)
    viewer = world.client(client="queuer")
    album = viewer.ok("getAlbum", {"id": stones})["album"]
    assert album["songCount"] == 9
    album = viewer.ok("getAlbum", {"id": "sh.al.demo.900000133"})["album"]
    assert album["songCount"] == 9 and songs(world, stones) == 1
    track = next(s for s in album["song"] if s["track"] == 3)
    song = viewer.ok("getSong", {"id": track["id"]})["song"]
    for key in ("albumId", "parent", "album", "coverArt", "year", "albumArtists"):
        assert song[key] == track[key], key
    info = viewer.ok("getAlbumInfo2", {"id": "sh.al.demo.900000133"})
    assert info == viewer.ok("getAlbumInfo2", {"id": stones})
    cover = viewer.request("getCoverArt", {"id": "al-sh.al.demo.900000133"}).content
    assert cover == viewer.request("getCoverArt", {"id": f"al-{stones}"}).content
    fills = world.services.fills
    assert fills is not None
    fills.resting_until = fills.clock() + 60  # a catalog failure a moment ago
    try:
        owned = next(s["id"] for s in album["song"] if not s["id"].startswith("sh."))
        ids = [s["id"] for s in album["song"]]
        viewer.ok("savePlayQueue", {"id": ids, "current": track["id"]})
    finally:
        fills.resting_until = 0.0
    assert songs(world, stones) == 9
    queue = viewer.ok("getPlayQueue")["playQueue"]
    assert len(queue["entry"]) == 9 and queue["entry"][0]["id"] == owned  # none left out


def test_a_failed_first_use_never_becomes_a_catalog_copy(
    shared_world: tuple[DeliveryWorld, Replay],
) -> None:
    world, _ = shared_world
    rivers = album_id(world, RIVERS.title)
    viewer = world.client(client="failing")
    album = viewer.ok("getAlbum", {"id": rivers})["album"]
    assert album["songCount"] == 14
    album = viewer.ok("getAlbum", {"id": "sh.al.demo.900000101"})["album"]
    assert album["songCount"] == 14
    track = next(s for s in album["song"] if s["id"].startswith("sh.tr."))
    engine = world.services.engine
    # Another album version: a split under either default album rule.
    engine.tag_hook = lambda comments: comments.__setitem__("albumversion", ["Split"])
    try:
        first = viewer.request("star", {"id": track["id"]}).json()["subsonic-response"]
        again = viewer.request("star", {"id": track["id"]}).json()["subsonic-response"]
    finally:
        engine.tag_hook = None
    assert first["status"] == again["status"] == "failed"
    assert songs(world, rivers) == 1
    # Navidrome kept the added songs apart: the write was undone, and the album needs a
    # look - it is not shown complete, and not tried again by itself.
    split = row(world, rivers) or {}
    assert (split["outcome"], split["reason"], split["plan"]) == ("review", SPLIT, None)
    fills = world.services.fills
    assert fills is not None
    assert not world.server.call(lambda: fills.due(rivers))
    assert viewer.ok("getAlbum", {"id": rivers})["album"]["songCount"] == 1

    async def releases() -> list[str]:
        rows = await world.services.store.fetchall("SELECT ref FROM releases")
        return [str(r["ref"]) for r in rows]

    assert "demo:900000101" not in world.server.call(releases)  # no second copy
    starred = viewer.ok("getStarred2")["starred2"].get("song", [])
    assert track["title"] not in [s["title"] for s in starred]


def test_catalog_ids_in_other_methods(shared_world: tuple[DeliveryWorld, Replay]) -> None:
    """A form POST body counts; an ID of a release shown with an owned album is that
    album's; an ID not in the library outside the read-only methods gets Navidrome's own
    answer."""
    world, _ = shared_world
    few = album_id(world, FEW.title)
    client = world.client(client="other-methods")
    client.ok("getAlbum", {"id": few})  # matched (deferred): shown with the owned album
    # Navidrome answers an album's similar songs with a random sample of its library.
    ours = client.ok("getSimilarSongs", {"id": "sh.al.demo.900000182"})["similarSongs"]
    assert ours.get("song") and not any(s["id"].startswith("sh.") for s in ours["song"])
    posted = client.request("getLyricsBySongId", {"id": "sh.tr.demo.999"}, http_method="POST")
    assert posted.json()["subsonic-response"]["lyricsList"] == {}
    navidrome = world.nd.client()
    assert client.error_code("getPlaylist", {"id": "sh.tr.demo.999"}) == navidrome.error_code(
        "getPlaylist", {"id": "sh.tr.demo.999"}
    )


def test_the_background_check_matches_every_album_and_writes_nothing(
    shared_world: tuple[DeliveryWorld, Replay],
) -> None:
    """Every album, one song or not: matched and kept with its plan, so a view shows it
    complete at once, even among many - and nothing is written."""
    world, replay = shared_world
    library_pass = world.services.library_pass
    assert library_pass is not None
    files = world.placeholder_files()
    world.server.call(library_pass.run_once)
    assert world.placeholder_files() == files
    assert (row(world, album_id(world, LONE.title)) or {}).get("outcome") == "none"
    assert any("lone" in line.lower() for line in replay.log)
    assert (row(world, album_id(world, QUARTER.title)) or {}).get("outcome") == "none"
    found = row(world, album_id(world, SALT.title)) or {}
    assert found.get("outcome") in ("deferred", "filled")  # (filled by another test's use)


def test_before_its_fill_a_part_s_track_plays_the_owned_song_and_the_album_id_fills_it(
    navidrome_factory: NavidromeFactory, tmp_path: Path
) -> None:
    """The remaster shown complete and not filled: its track owned in the one-song album
    plays that owned song; a star of the release's catalog album ID fills the owned album -
    never a catalog copy."""
    replay = replay_for()
    with world_with(navidrome_factory, tmp_path, [PART, WHOLE], replay) as world:
        part, whole = album_id(world, PART.title), album_id(world, WHOLE.title)
        viewer = world.client(client="viewer")
        album = viewer.ok("getAlbum", {"id": whole})["album"]
        assert album["songCount"] == 17
        album = viewer.ok("getAlbum", {"id": "sh.al.demo.900000021"})["album"]
        assert album["songCount"] == 17 and songs(world, whole) == 5
        copper = next(s for s in album["song"] if s["title"] == "Copper Station")
        assert copper["id"].startswith("sh.tr.")
        owned = world.nd.client().ok("getAlbum", {"id": part})["album"]["song"][0]["id"]
        played = viewer.request("stream", {"id": copper["id"]}).content
        assert played == world.nd.client().request("stream", {"id": owned}).content
        assert songs(world, whole) == 5  # a plain play fills nothing
        viewer.ok("star", {"albumId": "sh.al.demo.900000021"})
        assert songs(world, whole) == 17
        assert [a["id"] for a in viewer.ok("getStarred2")["starred2"]["album"]] == [whole]
        assert songs(world, part) == 1


def test_a_part_matched_again_stays_a_part_of_its_filled_album(
    navidrome_factory: NavidromeFactory, tmp_path: Path
) -> None:
    """Check again on a part whose album is filled: its songs play there, so it stays "part
    of" - never filled from another edition of that release, which would put the same songs
    in two albums; an edition change for it is refused too (it is not completed)."""
    replay = replay_for(2)
    with world_with(navidrome_factory, tmp_path, [PART, WHOLE], replay) as world:
        part, whole = album_id(world, PART.title), album_id(world, WHOLE.title)
        for n, ident in enumerate((whole, part)):
            open_album(world, ident, f"viewer-{n}")
        wait_for(world, whole, "deferred")
        world.client(client="user").ok("star", {"albumId": whole})
        wait_for(world, whole, "filled")
        fills = world.services.fills
        assert fills is not None

        async def check_again() -> None:  # as the dashboard's action does
            assert fills is not None
            await fills.check_again(part)

        world.server.call(check_again)
        again = row(world, part) or {}
        assert again.get("outcome") == "review"
        assert again["reason"].startswith(
            f"part of Neve Ashdown - Northern Letters (Remastered) (album {whole})"
        )

        async def change() -> None:
            assert fills is not None
            await fills.change_edition(part, "demo:900000001", None)

        with pytest.raises(ChoiceRefused, match="the album is not completed"):
            world.server.call(change)
        assert songs(world, part) == 1


def test_one_release_is_filled_once_whatever_fills_it_at_the_same_moment(
    navidrome_factory: NavidromeFactory, tmp_path: Path
) -> None:
    """Two owned albums shown complete with one release (an edition an administrator
    chose for each), used at the same moment: one fills, the other needs a look - the
    release in the library as another album - never both."""
    first = Album("BrokenMeadow", "Salt Two", (Track("Burning Engines", 1, seconds=301),))
    second = Album("BrokenMeadow", "Salt Too", (Track("Wild Cities", 2, seconds=256),))
    with world_with(navidrome_factory, tmp_path, [first, second], replay_for()) as world:
        idents = [album_id(world, first.title), album_id(world, second.title)]
        fills, catalog = world.services.fills, world.services.catalog
        assert fills is not None and catalog is not None
        outcomes: list[str] = []

        async def both() -> None:
            assert fills is not None and catalog is not None
            release = await catalog.album("900000203")
            for ident in idents:  # shown complete with it, nothing added
                owned = await fills._owned(ident)
                assert owned is not None
                links = confirm(owned, release)
                assert links is not None
                ref = str(release.ref)
                await fills._record(ident, Decision("deferred", "", release, links, [ref], ref),
                                    owned)  # fmt: skip

            async def one(ident: str) -> None:
                assert fills is not None
                decision = await fills.fill_album(ident, "a test")
                assert decision is not None
                outcomes.append(decision.outcome)

            async with anyio.create_task_group() as tg:
                for ident in idents:
                    tg.start_soon(one, ident)

        world.server.call(both)
        assert sorted(outcomes) == ["filled", "review"]
        assert sorted(songs(world, ident) for ident in idents) == [1, 13]
        reasons = [(row(world, ident) or {}).get("reason") for ident in idents]
        assert IN_LIBRARY in reasons


def test_folders_look_up_nothing_before_credentials_and_artists_are_no_albums(
    shared_world: tuple[DeliveryWorld, Replay],
) -> None:
    """A folder request, an album's view or a list whose credentials Navidrome refuses
    reads no completion state; an artist's folder is told from its directory answer and
    never reaches the album matcher."""
    world, _ = shared_world
    fills = world.services.fills
    assert fills is not None
    asked: list[str] = []
    # (Not ``any_shown``: a flag of the installation, read before a list needs a caller.)
    names = ("viewable", "view", "owner", "shown")
    originals = {name: getattr(fills, name) for name in names}

    def spy(name: str) -> Any:
        async def call(*args: Any, **kwargs: Any) -> Any:
            asked.append(name + ":" + ":".join(str(a) for a in args if isinstance(a, str)))
            return await originals[name](*args, **kwargs)

        return call

    few = album_id(world, FEW.title)
    found = world.nd.client().ok("search3", {"query": FEW.artist, "albumCount": 0})
    artist = found["searchResult3"]["artist"][0]["id"]
    for name in names:
        setattr(fills, name, spy(name))
    try:
        stranger = SubsonicClient(world.server.base_url, "admin", "not-the-password")
        for method, params in (
            ("getMusicDirectory", {"id": few}),
            ("getMusicDirectory", {"id": artist}),
            ("getMusicDirectory", {"id": "sh.al.demo.900000182"}),
            ("getAlbum", {"id": few}),
            ("getAlbum", {"id": "sh.al.demo.900000182"}),
            ("getAlbumList", {"type": "newest"}),
            ("getStarred", {}),
            ("search2", {"query": "uma okafor"}),
        ):
            assert stranger.error_code(method, params) == 40, method
        stranger.close()
        assert asked == []
        viewer = world.client(client="folder-viewer")
        directory = viewer.ok("getMusicDirectory", {"id": artist})["directory"]
        assert directory["child"]
        assert not [a for a in asked if a.startswith(("viewable:", "view:")) and artist in a]
        assert row(world, artist) is None  # no album match was made for the artist
    finally:
        for name in names:
            fills.__dict__.pop(name, None)


def test_a_pending_album_s_catalog_id_opens_it_in_every_format_and_method(
    navidrome_factory: NavidromeFactory, tmp_path: Path
) -> None:
    """Before its first use, the catalog ID of the release an owned album is shown
    complete from is that album in getAlbum and getMusicDirectory alike, in JSON, XML,
    JSONP and HEAD (the last two: Navidrome's own answer to the album, nothing added)."""
    with world_with(navidrome_factory, tmp_path, [FEW], replay_for()) as world:
        few = album_id(world, FEW.title)
        viewer = world.client(client="ids-viewer")
        viewer.ok("search3", {"query": "uma okafor"})  # shows it: matched, shown complete
        wait_for(world, few, "deferred")
        catalog = "sh.al.demo.900000182"
        for method, key in (("getAlbum", "album"), ("getMusicDirectory", "directory")):
            assert viewer.ok(method, {"id": catalog})[key]["id"] == few, method
            xml = viewer.request(method, {"id": catalog}, fmt="xml")
            assert xml.status_code == 200 and f'id="{few}"' in xml.text, method
            assert 'status="ok"' in xml.text, method
            for ident in (catalog, few):
                jsonp = viewer.request(
                    method, {"id": ident, "f": "jsonp", "callback": "cb"}, fmt="xml"
                )
                assert jsonp.text.startswith("cb("), (method, ident)
                assert '"status":"ok"' in jsonp.text and few in jsonp.text, (method, ident)
            head = viewer.request(method, {"id": catalog}, http_method="HEAD")
            assert head.status_code == 200 and head.content == b"", method
        assert songs(world, few) == 1  # nothing written by any of them


def test_an_album_answer_is_read_after_a_slow_decision(
    navidrome_factory: NavidromeFactory, tmp_path: Path
) -> None:
    """The decision on an album shown complete can wait for the catalog. An account
    removed meanwhile gets no track list, in getMusicDirectory as in getAlbum: the answer
    is read after the decision, with the request's credentials."""
    with world_with(navidrome_factory, tmp_path, [FEW], replay_for()) as world:
        few = album_id(world, FEW.title)
        world.client(client="ids-viewer").ok("search3", {"query": "uma okafor"})
        wait_for(world, few, "deferred")
        fills = world.services.fills
        assert fills is not None
        view = fills.view
        for method in ("getMusicDirectory", "getAlbum"):
            user = f"leaver-{method.lower()}"
            ident = world.nd.create_user(user, "invented-leaver-password")
            leaver = SubsonicClient(world.server.base_url, user, "invented-leaver-password")

            async def slow(album: str, client: Any, *, ident: str = ident) -> Any:
                found = await view(album, client)
                await anyio.to_thread.run_sync(lambda: world.nd.native("DELETE", f"user/{ident}"))
                return found

            fills.view = slow  # type: ignore[method-assign]
            try:
                answer = leaver.request(method, {"id": few})
            finally:
                fills.__dict__.pop("view", None)
                leaver.close()
            body = answer.json()["subsonic-response"]
            assert body["status"] == "failed", (method, body)
            assert "Song" not in answer.text and FEW.tracks[0].title not in answer.text, method

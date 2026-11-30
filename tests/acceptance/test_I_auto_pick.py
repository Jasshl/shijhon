"""Suite I (continued) - automatic picks and an administrator's choices, against a real
Navidrome with the demo catalog's records replayed (copies of its releases under other IDs
make several plausible editions).

An album with several plausible editions, or a release numbered differently from the owned
files, is always matched with the most likely release (there is no setting): shown complete
at once, filled on first use, the release's numbering kept - by a view and by the
background check alike. An album no release completes (here: its songs only on a release
with another title) is not completed: it keeps its owned songs only, and search results and
artist pages show the catalog's editions of it beside it; completed albums hide theirs. An
administrator can change a pick's edition while nothing is added, or leave the album with
its own songs (Don't complete): then the catalog's album of its name is hidden too, a use of
that album's songs is refused, and Complete again matches it again. A part of another owned
album follows the album its release is picked for.
"""

from __future__ import annotations

import copy
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from shijhon.fill.fills import CHANGED, NOT_COMPLETED, ChoiceRefused
from shijhon.matching.matcher import NUMBERED_DIFFERENTLY, OTHER_TITLES, SEVERAL
from tests.conftest import NavidromeFactory
from tests.harness.collection import prepare_collection
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.library import Album, Track, write_album
from tests.harness.logs import collected
from tests.harness.replay import Replay

ESME = "Esme Ashdown"
# Two songs of "CRIMSON.", which the catalog has twice here (the same explicit edition).
EDITIONS = Album(
    ESME,
    "CRIMSON.",
    (Track("NORTHERN.", 1, seconds=118), Track("AMBER.", 2, seconds=187)),
    recording_date="2010",
)
# Two songs of "PALE RIVERS.", numbered as "CRIMSON." numbers them: the release has them as
# 14 and 13, and its own 1 and 2 (COPPER., PAPER.) to add.
RENUMBERED = Album(
    ESME,
    "PALE RIVERS.",
    (Track("NORTHERN.", 1, seconds=118), Track("AMBER.", 2, seconds=187)),
    recording_date="2010",
)
# One song, found by its ISRC on "CRIMSON." only: the catalog's "Golden Hours" lacks it.
GOLDEN = Album(
    ESME,
    "Golden Hours",
    (Track("NORTHERN.", 1, seconds=118, isrc="ZZSHJ0000073"),),
    recording_date="2010",
)
# One song each of albums the catalog has twice here.
SALT = Album("BrokenMeadow", "Salt 2", (Track("Burning Engines", 1, seconds=301),),
             recording_date="1984")  # fmt: skip
STONES = Album("Jonah Fairbanks", "wild stones", (Track("FROZEN", 1, seconds=194),),
               recording_date="2010")  # fmt: skip
WOLVES = Album(
    "Uma Okafor",
    "Bright Wolves 2 (Original Motion Picture Soundtrack)",
    (Track("Northern Machines", 11, seconds=84),),
    recording_date="2012",
)
IRON = Album("Oren Garrow", "Iron Wolves", (Track("Distant Towers", 1, seconds=274),),
             recording_date="2006")  # fmt: skip
# One song tagged "Northern Letters", five "Northern Letters (Remastered)": one release.
PART = Album(
    "Neve Ashdown",
    "Northern Letters",
    (Track("Copper Station", 0, seconds=243),),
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
# The catalog's records copied under these IDs (900009xxx: unused by the demo records).
COPIES = {"900000117": "900009117", "900000203": "900009203", "900000133": "900009133",
          "900000182": "900009182", "900000296": "900009296", "900000021": "900009021"}  # fmt: skip
GOLDEN_ID = "900009300"


def _copy(replay: Replay, source: str, ident: str) -> dict[str, Any]:
    """An album record copied under another ID (its tracks too), the same otherwise."""
    record = copy.deepcopy(replay.by_path[f"albums/{source}"])
    body = record["body"]
    body["ref"]["id"] = ident
    body["upc"] = f"99{ident}"
    for n, track in enumerate(body["tracks"], 1):
        track["ref"]["id"] = f"{ident}{n:02d}"
        track["album"] = {"catalog": "demo", "id": ident}
    record.update(name=f"album-{ident}", path=f"albums/{ident}")
    replay.by_path[record["path"]] = record
    return record


def _search(replay: Replay, term: str, *ids: str, artists: tuple[dict[str, Any], ...] = ()) -> None:
    """A recorded search for ``term`` that finds these albums (and artists)."""
    albums = []
    for ident in ids:
        body = {k: v for k, v in replay.by_path[f"albums/{ident}"]["body"].items() if k != "tracks"}
        albums.append(body)
    replay.searches[term] = {
        "name": f"search-{term}",
        "path": "search",
        "status": 200,
        "params": {"term": term},
        "body": {"artists": list(artists), "albums": albums, "songs": []},
    }


def replay_for_picks() -> Replay:
    replay = Replay()
    for source, ident in COPIES.items():
        _copy(replay, source, ident)
    golden = _copy(replay, "900000117", GOLDEN_ID)["body"]  # without NORTHERN.
    golden["title"] = "Golden Hours"
    for n, track in enumerate(golden["tracks"], 1):
        track["isrc"] = f"ZZSHJ93{n:05d}"
        track["album_title"] = "Golden Hours"
    golden["tracks"][0]["title"] = "MORNING."
    esme = {"ref": {"catalog": "demo", "id": "900000086"}, "name": ESME}
    _search(replay, "esme ashdown crimson.", "900000117", "900009117")
    replay.aliases["esme ashdown pale rivers."] = "bright canyon"
    _search(replay, "esme ashdown golden hours", GOLDEN_ID)
    _search(replay, "golden hours", GOLDEN_ID)
    _search(replay, "esme ashdown", "900000117", "900000101", GOLDEN_ID, artists=(esme,))
    releases = [
        {k: v for k, v in replay.by_path[f"albums/{i}"]["body"].items() if k != "tracks"}
        for i in ("900000117", "900009117", "900000084", "900000101", GOLDEN_ID)
    ]
    path = "artists/900000086/releases"
    replay.by_path[path] = {"name": "releases-esme", "path": path, "status": 200, "body": releases}
    for term in ("brokenmeadow salt 2", "salt 2"):
        _search(replay, term, "900000203", "900009203")
    _search(replay, "jonah fairbanks wild stones", "900000133", "900009133")
    _search(replay, f"uma okafor {WOLVES.title.lower()}", "900000182", "900009182")
    _search(replay, "oren garrow iron wolves", "900000296", "900009296")
    for title in ("northern letters", "northern letters (remastered)"):
        _search(replay, f"neve ashdown {title}", "900000021", "900009021")
    return replay


@pytest.fixture(scope="module")
def replay() -> Replay:
    return replay_for_picks()


@contextmanager
def world_with(
    factory: NavidromeFactory,
    tmp: Path,
    albums: list[Album],
    replay: Replay,
    catalog_settings: dict[str, Any] | None = None,
) -> Iterator[DeliveryWorld]:
    nd = factory()
    for album in albums:
        write_album(nd.music, album)
    nd.scan(full=True)
    fill = {"enabled": True, "open_budget_seconds": 15, "background_pause_seconds": 0,
            "pass_start_seconds": 3600,  # (the background check is run by hand)
            "pass_requests_per_second": 50}  # fmt: skip
    with delivery_world(
        nd, tmp, catalog=replay.catalog(), fill=fill, catalog_settings=catalog_settings
    ) as world:
        world.app.dashboard.attempts.limit = 10_000
        prepare_collection(nd, world.server)
        yield world


@pytest.fixture(scope="module")
def world(
    navidrome_factory: NavidromeFactory,
    tmp_path_factory: pytest.TempPathFactory,
    replay: Replay,
) -> Iterator[DeliveryWorld]:
    albums = [EDITIONS, RENUMBERED, GOLDEN, SALT, STONES, WOLVES, IRON]
    with world_with(navidrome_factory, tmp_path_factory.mktemp("picks"), albums, replay) as w:
        yield w


def album_id(world: DeliveryWorld, title: str) -> str:
    found = world.nd.client().ok("search3", {"query": title, "artistCount": 0, "songCount": 0})
    [ident] = [a["id"] for a in found["searchResult3"]["album"] if a["name"] == title]
    return str(ident)


def row(world: DeliveryWorld, ident: str) -> dict[str, Any] | None:
    async def read() -> dict[str, Any] | None:
        found = await world.services.store.fetchone(
            "SELECT outcome, release_ref, reason, candidates, plan, picked, title, artist,"
            " owned_songs, release_tracks FROM album_matches WHERE album_id = ?",
            [ident],
        )
        return dict(found) if found else None

    return world.server.call(read)


def wait_for(world: DeliveryWorld, ident: str, outcome: str) -> dict[str, Any]:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        found = row(world, ident)
        if found is not None and found["outcome"] == outcome:
            return found
        time.sleep(0.1)
    raise AssertionError(f"{ident}: {row(world, ident)}")


def songs(world: DeliveryWorld, ident: str) -> list[dict[str, Any]]:
    return list(world.nd.client().ok("getAlbum", {"id": ident})["album"]["song"])


def view(world: DeliveryWorld, ident: str, client: str = "viewer") -> dict[str, Any]:
    viewer = world.client(client=client)
    return dict(viewer.ok("getAlbum", {"id": ident})["album"])


def run_check(world: DeliveryWorld) -> None:
    """One run of the background check."""
    library_pass = world.services.library_pass
    assert library_pass is not None

    async def run() -> None:
        assert library_pass is not None
        assert await library_pass.run_once() is not None

    world.server.call(run)


def fills_of(world: DeliveryWorld) -> Any:
    fills = world.services.fills
    assert fills is not None
    return fills


def test_several_editions_are_settled_by_a_pick(world: DeliveryWorld, replay: Replay) -> None:
    ident = album_id(world, EDITIONS.title)
    with collected("shijhon.fill.fills") as lines:
        album = view(world, ident)
    # Complete at once with the first edition found, nothing written.
    assert album["songCount"] == 14 and len(album["song"]) == 14
    assert len(songs(world, ident)) == 2
    found = wait_for(world, ident, "deferred")
    assert found["picked"] == SEVERAL and found["release_ref"] == "demo:900000117"
    assert sorted(found["candidates"].split(",")) == ["demo:900000117", "demo:900009117"]
    assert any(
        line.startswith(f"album matched by an automatic pick: {ESME} - CRIMSON. (2 owned):"
                        " demo:900000117, 1 other release(s) plausible")
        for line in lines
    )  # fmt: skip
    # Filled on first use, like any match.
    track = next(s for s in album["song"] if s["id"].startswith("sh.tr."))
    before = replay.api_requests
    world.client(client="viewer").ok("star", {"id": track["id"]})
    assert len(songs(world, ident)) == 14 and replay.api_requests - before <= 1
    filled = row(world, ident) or {}
    assert (filled["outcome"], filled["picked"]) == ("filled", SEVERAL)


def test_a_release_numbered_differently_is_picked_and_keeps_its_numbers(
    world: DeliveryWorld,
) -> None:
    ident = album_id(world, RENUMBERED.title)
    owned = {s["id"]: s["track"] for s in songs(world, ident)}
    album = view(world, ident)
    assert album["songCount"] == 14
    found = wait_for(world, ident, "deferred")
    assert (found["picked"], found["release_ref"]) == (NUMBERED_DIFFERENTLY, "demo:900000101")
    numbers = sorted((s["track"], s["title"]) for s in album["song"])
    assert numbers[:4] == [(1, "COPPER."), (1, "NORTHERN."), (2, "AMBER."), (2, "PAPER.")]
    world.client(client="viewer").ok("star", {"albumId": "sh.al.demo.900000101"})  # first use
    filled = songs(world, ident)
    assert len(filled) == 14 and (row(world, ident) or {}).get("outcome") == "filled"
    # The owned files as they were; the added songs with the release's numbers.
    assert {s["id"]: s["track"] for s in filled if s["id"] in owned} == owned
    added = sorted((s["track"], s["title"]) for s in filled if s["id"] not in owned)
    assert added[:2] == [(1, "COPPER."), (2, "PAPER.")] and len(added) == 12


@pytest.mark.parametrize("duplicate_additions", [False, True])
def test_a_chosen_edition_keeps_its_numbering_and_added_positions_unique(
    navidrome_factory: NavidromeFactory, tmp_path: Path, duplicate_additions: bool
) -> None:
    """Change edition before any use: the chosen release may put a song where an owned one
    is (it keeps its numbering, as a pick does), never two songs to add at one place; only
    the album's match changes, and its first use fills it from the chosen release."""
    replay = replay_for_picks()
    other = _copy(replay, "900000101", "900009101")["body"]
    if duplicate_additions:
        other["tracks"][1]["number"] = 1
    with world_with(navidrome_factory, tmp_path, [RENUMBERED], replay) as world:
        fills = fills_of(world)
        ident = album_id(world, RENUMBERED.title)
        owned = {s["id"]: s["track"] for s in songs(world, ident)}
        assert view(world, ident)["songCount"] == 14
        before = wait_for(world, ident, "deferred")
        assert before["release_ref"] == "demo:900000101"
        files = world.placeholder_files()

        async def change() -> Any:
            return await fills.change_edition(ident, "demo:900009101", None)

        if duplicate_additions:
            with pytest.raises(ChoiceRefused, match="two tracks to add"):
                world.server.call(change)
            assert row(world, ident) == before
            assert {s["id"]: s["track"] for s in songs(world, ident)} == owned
            return
        decision = world.server.call(change)
        assert (decision.outcome, decision.removed, decision.shares) == ("deferred", 0, True)
        changed = row(world, ident) or {}
        assert (changed["release_ref"], changed["picked"]) == ("demo:900009101", "")
        assert changed["reason"].endswith(CHANGED) and changed["plan"]
        assert world.placeholder_files() == files and len(songs(world, ident)) == 2
        shown = view(world, ident)["song"]
        assert len(shown) == 14
        assert any(s["id"].startswith("sh.tr.demo.900009101") for s in shown)
        world.client(client="viewer").ok("star", {"albumId": "sh.al.demo.900009101"})
        filled = songs(world, ident)
        assert len(filled) == 14 and (row(world, ident) or {}).get("outcome") == "filled"
        assert {s["id"]: s["track"] for s in filled if s["id"] in owned} == owned
        added = [(s.get("discNumber", 1), s["track"]) for s in filled if s["id"] not in owned]
        assert len(added) == len(set(added)) == 12


def test_dont_complete_hides_the_catalog_album_of_its_name_and_complete_again_undoes_it(
    navidrome_factory: NavidromeFactory, tmp_path: Path
) -> None:
    """Apps never show two albums of one name (owner's decision 2026-11-26): an album an
    administrator chose not to complete shows its own songs, the catalog's album of its name
    is not shown beside it in searches or on the artist page, and a use of that album's
    songs is refused. Complete again matches the album again."""
    replay = replay_for_picks()
    with world_with(navidrome_factory, tmp_path, [RENUMBERED], replay) as world:
        fills = fills_of(world)
        ident = album_id(world, RENUMBERED.title)
        assert view(world, ident)["songCount"] == 14
        files = world.placeholder_files()
        decision = world.server.call(lambda: fills.dont_complete(ident, None))
        assert (decision.outcome, decision.removed) == ("kept", 0)
        found = row(world, ident) or {}
        assert (found["outcome"], found["reason"], found["plan"]) == ("kept", NOT_COMPLETED, None)
        before = replay.api_requests
        assert view(world, ident)["songCount"] == 2  # its own songs, and nothing asked
        assert replay.api_requests == before
        artists = world.nd.client().ok("search3", {"query": ESME})["searchResult3"]["artist"]
        [artist] = [a["id"] for a in artists if a["name"] == ESME]
        client = world.client(client="manual-choice")
        catalog_id = "sh.al.demo.900000101"
        for method, params, result in (
            ("search3", {"query": ESME}, "searchResult3"),
            ("getArtist", {"id": artist}, "artist"),
        ):
            ids = [a["id"] for a in client.ok(method, params)[result]["album"]]
            assert ident in ids and catalog_id not in ids, method
        # A use of one of that album's songs (an app may hold its ID) is refused.
        track = replay.by_path["albums/900000101"]["body"]["tracks"][0]["ref"]["id"]
        refused = client.request("star", {"id": f"sh.tr.demo.{track}"}).json()
        assert refused["subsonic-response"]["status"] == "failed"
        assert world.placeholder_files() == files and len(songs(world, ident)) == 2
        assert (row(world, ident) or {}).get("outcome") == "kept"
        with pytest.raises(ChoiceRefused, match="its own songs already"):
            world.server.call(lambda: fills.dont_complete(ident, None))
        # Complete again: matched again, shown complete; nothing added.
        again = world.server.call(lambda: fills.complete_again(ident))
        assert again is not None and again.outcome == "deferred"
        assert view(world, ident)["songCount"] == 14 and len(songs(world, ident)) == 2
        for method, params, result in (
            ("search3", {"query": ESME}, "searchResult3"),
            ("getArtist", {"id": artist}, "artist"),
        ):
            ids = [a["id"] for a in client.ok(method, params)[result]["album"]]
            assert ident in ids and catalog_id not in ids, method


@pytest.mark.parametrize("twins", ["explicit", "both"])
def test_dont_complete_hides_every_catalog_edition_of_its_name(
    navidrome_factory: NavidromeFactory, tmp_path: Path, twins: str
) -> None:
    """The catalog has several editions of the album's very name and year: the clean one,
    an explicit one, and a shorter clean one (5 tracks, not 14). With Don't complete none
    of them is shown beside the album - neither the editions the edition rules would keep
    on a card of their own by size, nor, with clean and explicit editions both shown
    (``twins`` "both"), the clean ones - while another album of the artist still is."""
    replay = replay_for_picks()
    explicit = _copy(replay, "900000101", "900009104")["body"]
    explicit.update(explicit=True, clean=False)
    for track in explicit["tracks"]:
        track.update(explicit=True, clean=False)
    shorter = _copy(replay, "900000101", "900009105")["body"]
    shorter.update(tracks=shorter["tracks"][:5], track_count=5)
    esme = {"ref": {"catalog": "demo", "id": "900000086"}, "name": ESME}
    listed = ("900000117", "900000101", "900009104", "900009105", GOLDEN_ID)
    _search(replay, "esme ashdown", *listed, artists=(esme,))
    path = "artists/900000086/releases"
    replay.by_path[path]["body"] = [
        {k: v for k, v in replay.by_path[f"albums/{i}"]["body"].items() if k != "tracks"}
        for i in listed
    ]
    with world_with(navidrome_factory, tmp_path, [RENUMBERED], replay, {"twins": twins}) as world:
        fills = fills_of(world)
        ident = album_id(world, RENUMBERED.title)
        assert view(world, ident)["songCount"] == 14
        decision = world.server.call(lambda: fills.dont_complete(ident, None))
        assert decision.outcome == "kept"
        artists = world.nd.client().ok("search3", {"query": ESME})["searchResult3"]["artist"]
        [artist] = [a["id"] for a in artists if a["name"] == ESME]
        client = world.client(client="every-edition")
        same_name = {f"sh.al.demo.{i}" for i in ("900000101", "900009104", "900009105")}
        for method, params, result in (
            ("search3", {"query": ESME}, "searchResult3"),
            ("getArtist", {"id": artist}, "artist"),
        ):
            ids = [a["id"] for a in client.ok(method, params)[result]["album"]]
            assert ident in ids and not same_name & set(ids), (method, ids)
            assert "sh.al.demo.900000117" in ids, method  # another album: shown


def test_dont_complete_hides_the_songs_of_the_catalog_albums_it_hides(
    navidrome_factory: NavidromeFactory, tmp_path: Path
) -> None:
    """With Don't complete the catalog's album of the name is hidden, and so are its songs
    the owned album does not have - in a search's songs and in the artist's top songs - while
    the owned album's songs and other albums' songs stay. Shown complete before, the album's
    missing songs were its own and showed."""
    replay = replay_for_picks()
    pale = replay.by_path["albums/900000101"]["body"]["tracks"]
    other = replay.by_path["albums/900000203"]["body"]["tracks"][1]  # another album's song
    _search(replay, "pale rivers.", "900000101")
    replay.searches["pale rivers."]["body"]["songs"] = [*pale[:3], other]
    path = "artists/900000086/top-songs"
    replay.by_path[path] = {"name": "top-esme", "path": path, "status": 200,
                            "body": [*pale[:2], other]}  # fmt: skip
    catalog_only = {f"sh.tr.demo.{t['ref']['id']}" for t in pale[:3]}
    elsewhere = f"sh.tr.demo.{other['ref']['id']}"
    with world_with(navidrome_factory, tmp_path, [RENUMBERED], replay) as world:
        fills = fills_of(world)
        ident = album_id(world, RENUMBERED.title)
        assert view(world, ident)["songCount"] == 14
        wait_for(world, ident, "deferred")
        client = world.client(client="not-completed")

        def top() -> set[str]:
            found = client.ok("getTopSongs", {"artist": ESME})["topSongs"].get("song", [])
            return {s["id"] for s in found if s["id"].startswith("sh.")}

        albums, tracks = catalog_found(client, "pale rivers.")
        assert albums == set() and tracks == catalog_only | {elsewhere}, (albums, tracks)
        assert top() == {f"sh.tr.demo.{t['ref']['id']}" for t in pale[:2]} | {elsewhere}
        decision = world.server.call(lambda: fills.dont_complete(ident, None))
        assert decision.outcome == "kept"
        found = client.ok("search3", {"query": "pale rivers."})["searchResult3"]
        assert ident in {a["id"] for a in found["album"]}
        owned = {s["id"] for s in songs(world, ident)}
        assert owned <= {s["id"] for s in found["song"]}  # its own songs stay
        albums, tracks = catalog_found(client, "pale rivers.")
        assert albums == set() and tracks == {elsewhere}, (albums, tracks)
        assert top() == {elsewhere}


def test_an_album_no_release_completes_shows_the_catalog_s_editions_beside_it(
    world: DeliveryWorld,
) -> None:
    golden, editions, renumbered = (
        album_id(world, a.title) for a in (GOLDEN, EDITIONS, RENUMBERED)
    )
    album = view(world, golden)
    assert album["songCount"] == 1  # the owned song only
    found = wait_for(world, golden, "none")  # not completed
    assert found["reason"] == OTHER_TITLES and not found["picked"]
    for ident in (editions, renumbered):  # matched (picked): their editions stay hidden
        view(world, ident, "settler")
        assert (row(world, ident) or {}).get("outcome") in ("deferred", "filled")
    client = world.client(client="searcher")
    # A search: the owned album and the catalog's.
    found_albums = client.ok("search3", {"query": "golden hours"})["searchResult3"]["album"]
    ids = [a["id"] for a in found_albums]
    assert golden in ids and f"sh.al.demo.{GOLDEN_ID}" in ids
    # The artist page: the same, and no edition of the matched albums.
    artists = world.nd.client().ok("search3", {"query": ESME, "albumCount": 0})
    [artist] = [a["id"] for a in artists["searchResult3"]["artist"] if a["name"] == ESME]
    page = client.ok("getArtist", {"id": artist})["artist"]["album"]
    added = [a for a in page if a["id"].startswith("sh.")]
    assert [a["name"] for a in added] == ["Golden Hours"]
    # It plays as a catalog album.
    catalog_album = client.ok("getAlbum", {"id": f"sh.al.demo.{GOLDEN_ID}"})["album"]
    assert catalog_album["songCount"] == 14 and len(songs(world, golden)) == 1


def test_a_pick_s_edition_can_change_until_its_songs_are_added(world: DeliveryWorld) -> None:
    """While nothing is added, Change edition only changes the album's match: it is shown
    complete with the chosen release at once, no longer as a pick, nothing written; a
    release that cannot complete it is refused."""
    fills = fills_of(world)
    wolves = album_id(world, WOLVES.title)
    view(world, wolves, "lister")
    found = wait_for(world, wolves, "deferred")
    assert (found["picked"], found["release_ref"]) == (SEVERAL, "demo:900000182")
    files = world.placeholder_files()
    for release, why in (
        ("demo:900000182", "the album is completed from this release"),
        ("demo:900000101", "an owned track is not on this release"),
        ("other:900000182", "a release of another catalog"),
        ("demo:999999999", "the catalog has no such release"),
    ):
        with pytest.raises(ChoiceRefused, match=why):
            world.server.call(lambda r=release: fills.change_edition(wolves, r, None))
    assert row(world, wolves) == found
    decision = world.server.call(lambda: fills.change_edition(wolves, "demo:900009182", None))
    assert (decision.outcome, decision.removed) == ("deferred", 0)
    changed = row(world, wolves) or {}
    assert (changed["outcome"], changed["release_ref"], changed["picked"]) == (
        "deferred", "demo:900009182", "")  # fmt: skip
    assert sorted(changed["candidates"].split(",")) == ["demo:900000182", "demo:900009182"]
    assert world.placeholder_files() == files and len(songs(world, wolves)) == 1
    shown = view(world, wolves, "after-change")["song"]
    assert len(shown) == 19 and any(s["id"].startswith("sh.tr.demo.900009182") for s in shown)
    # Its first use fills it from the chosen release.
    world.client(client="lister").ok("star", {"albumId": wolves})
    filled = row(world, wolves) or {}
    assert (filled["outcome"], filled["release_ref"]) == ("filled", "demo:900009182")
    assert len(songs(world, wolves)) == 19


OTHER_YEAR = "900009417"  # "CRIMSON." again, of 2024 and with other songs after the 2nd


def replay_with_another_year() -> Replay:
    """The demo records, with "CRIMSON." also as an edition of another year whose songs
    after the owned two are others (other titles and recordings), as the NaviBeat check of
    2026-11-26 had it. A search for "crimson." finds both editions and three songs of each
    that the owned album lacks; the artist's releases list both."""
    replay = replay_for_picks()
    other = _copy(replay, "900000117", OTHER_YEAR)["body"]
    other["release_date"] = "2024-03-10"
    for n, track in enumerate(other["tracks"], 1):
        track["release_date"] = "2024-03-10"
        if n > 2:
            track.update(title=f"{track['title']} (2024)", isrc=f"ZZSHJ94{n:05d}")
    original = replay.by_path["albums/900000117"]["body"]["tracks"]
    for term in ("crimson.", "esme ashdown crimson."):
        _search(replay, term, "900000117", OTHER_YEAR)
    replay.searches["crimson."]["body"]["songs"] = [*original[2:5], *other["tracks"][2:5]]
    body = {k: v for k, v in other.items() if k != "tracks"}
    replay.by_path["artists/900000086/releases"]["body"].append(body)
    return replay


def catalog_found(client: Any, term: str) -> tuple[set[str], set[str]]:
    """The catalog albums and songs a search adds."""
    found = client.ok("search3", {"query": term})["searchResult3"]
    albums = {a["id"] for a in found.get("album", []) if a["id"].startswith("sh.")}
    tracks = {s["id"] for s in found.get("song", []) if s["id"].startswith("sh.")}
    return albums, tracks


@pytest.mark.parametrize("cache", ["fresh", "warm"])
def test_after_change_edition_the_chosen_edition_is_hidden_and_the_old_one_s_songs_too(
    navidrome_factory: NavidromeFactory, tmp_path: Path, cache: str
) -> None:
    """Apps never show two albums of one name: an owned album shown complete hides the
    catalog's card of the release it is completed from - the one chosen by Change edition
    from the change on, in a search the catalog's cache answers (``warm``: searched before
    the change) as in a new one, and on the artist page. The songs of the edition it no
    longer is completed from go with that edition's card; the chosen edition's songs it
    lacks are its own and stay. Before the change the other year's edition is an album of
    its own: its card and songs show."""
    replay = replay_with_another_year()
    with world_with(navidrome_factory, tmp_path, [EDITIONS], replay) as world:
        fills = fills_of(world)
        ident = album_id(world, EDITIONS.title)
        assert view(world, ident)["songCount"] == 14
        assert wait_for(world, ident, "deferred")["release_ref"] == "demo:900000117"
        client = world.client(client=f"after-change-{cache}")
        first = {f"sh.tr.demo.9000001{n}" for n in (21, 22, 23)}  # songs 3 to 5 of each
        chosen = {f"sh.tr.demo.{OTHER_YEAR}{n:02d}" for n in (3, 4, 5)}
        artists = world.nd.client().ok("search3", {"query": ESME})["searchResult3"]["artist"]
        [artist] = [a["id"] for a in artists if a["name"] == ESME]
        if cache == "warm":
            albums, tracks = catalog_found(client, "crimson.")
            assert albums == {f"sh.al.demo.{OTHER_YEAR}"}, albums
            assert tracks == first | chosen, tracks
            page = client.ok("getArtist", {"id": artist})["artist"]["album"]
            assert f"sh.al.demo.{OTHER_YEAR}" in {a["id"] for a in page}
        decision = world.server.call(
            lambda: fills.change_edition(ident, f"demo:{OTHER_YEAR}", None)
        )
        assert decision.outcome == "deferred"
        before = replay.api_requests
        albums, tracks = catalog_found(client, "crimson.")
        assert albums == set(), albums
        assert tracks == chosen, tracks
        page = client.ok("getArtist", {"id": artist})["artist"]["album"]
        ids = [a["id"] for a in page]
        assert ident in ids and not {"sh.al.demo.900000117", f"sh.al.demo.{OTHER_YEAR}"} & set(ids)
        if cache == "warm":  # the catalog's search and discography answered from the caches
            asked = replay.log[before:]
            assert not [e for e in asked if e.startswith(("search", "artists/"))], asked
        assert view(world, ident)["songCount"] == 14


def test_the_background_check_picks_as_a_view_does_and_writes_nothing(
    navidrome_factory: NavidromeFactory, tmp_path: Path, replay: Replay
) -> None:
    with world_with(navidrome_factory, tmp_path, [IRON, GOLDEN, STONES], replay) as world:
        iron, golden, stones = (album_id(world, a.title) for a in (IRON, GOLDEN, STONES))
        files = world.placeholder_files()
        run_check(world)
        for ident, album, tracks in ((iron, IRON, 13), (stones, STONES, 9)):
            found = row(world, ident) or {}
            assert (found["outcome"], found["picked"]) == ("deferred", SEVERAL), album.title
            assert (found["title"], found["artist"]) == (album.title, album.artist)
            assert (found["owned_songs"], found["release_tracks"]) == (1, tracks)
        assert (row(world, golden) or {}).get("reason") == OTHER_TITLES
        assert world.placeholder_files() == files
        before = replay.api_requests
        run_check(world)  # matched once: nothing asked again
        assert replay.api_requests == before
        album = view(world, iron)  # shown complete at once, from its plan
        assert album["songCount"] == 13 and len(songs(world, iron)) == 1
        assert replay.api_requests == before


def test_a_part_follows_the_album_its_release_is_picked_for(
    navidrome_factory: NavidromeFactory, tmp_path: Path, replay: Replay
) -> None:
    with world_with(navidrome_factory, tmp_path, [PART, WHOLE], replay) as world:
        fills = fills_of(world)
        part, whole = album_id(world, PART.title), album_id(world, WHOLE.title)
        album = view(world, whole)
        assert album["songCount"] == 17
        found = wait_for(world, whole, "deferred")
        assert (found["picked"], found["release_ref"]) == (SEVERAL, "demo:900000021")
        reviewed = wait_for(world, part, "review")
        assert reviewed["reason"] == (
            f"part of Neve Ashdown - Northern Letters (Remastered) (album {whole}):"
            " shown complete there"
        )
        world.client(client="viewer").ok("star", {"albumId": "sh.al.demo.900000021"})
        assert len(songs(world, whole)) == 17 and len(songs(world, part)) == 1
        assert (row(world, whole) or {}).get("outcome") == "filled"

        async def check_again() -> set[str]:  # Check again, on the part
            await fills.check_again(part)
            return set(await fills.unsettled([part, whole]))

        # Still its part, with its album's release: it hides the catalog's editions.
        assert world.server.call(check_again) == set()
        again = row(world, part) or {}
        assert again["reason"].startswith("part of ") and again["release_ref"] == ("demo:900000021")


def test_the_background_check_matches_one_release_s_albums_once(
    navidrome_factory: NavidromeFactory, tmp_path: Path, replay: Replay
) -> None:
    """Both albums of one release: one run makes the pick the album's plan and the other
    its part; the next run has nothing to do. Left with its own songs by an administrator,
    the album and its part still hide the catalog's editions (never two albums of one
    name)."""
    with world_with(navidrome_factory, tmp_path, [PART, WHOLE], replay) as world:
        whole, part = album_id(world, WHOLE.title), album_id(world, PART.title)
        run_check(world)
        found = row(world, whole) or {}
        assert (found["outcome"], found["picked"]) == ("deferred", SEVERAL)
        found = row(world, part) or {}
        assert found["outcome"] == "review"
        assert found["reason"].startswith("part of Neve Ashdown - Northern Letters (Remastered)")
        before = replay.api_requests
        run_check(world)
        assert replay.api_requests == before
        fills = fills_of(world)

        async def not_completed() -> tuple[set[str], set[str]]:
            settled = set(await fills.unsettled([whole, part]))
            await fills.dont_complete(whole, None)
            return settled, set(await fills.unsettled([whole, part]))

        assert world.server.call(not_completed) == (set(), set())
        assert (row(world, part) or {}).get("outcome") == "review"  # still its part


def test_a_pick_fills_the_album_whose_new_tracks_keep_their_own_places(
    navidrome_factory: NavidromeFactory, tmp_path: Path
) -> None:
    """One release, two albums: the one with the closest title would get the fill, but two
    of the tracks it would add share a number on the release (the other album owns both) -
    the release fills the other album, and the closest-titled one is its part."""
    replay = replay_for_picks()
    for ident in ("900009521", "900009522"):  # two editions, its tracks 2 and 3 both at 2
        body = _copy(replay, "900000021", ident)["body"]
        body["tracks"][2]["number"] = 2
    for title in ("northern letters", "northern letters (remastered)"):
        _search(replay, f"neve ashdown {title}", "900009521", "900009522")
    closest = Album(  # one song, the release's title
        "Neve Ashdown",
        "Northern Letters (Remastered)",
        (Track("Copper Station", 0, seconds=243),),
        recording_date="1962",
    )
    most = Album(  # four songs, among them the two numbered 2 on the release
        "Neve Ashdown",
        "Northern Letters",
        (
            Track("Crimson Mirrors", 1, seconds=259),
            Track("Open", 2, seconds=181),
            Track("Faded Wolves", 3, seconds=208),
            Track("Open Mirrors", 4, seconds=207),
        ),
        recording_date="1962",
    )
    with world_with(navidrome_factory, tmp_path, [closest, most], replay) as world:
        target, part = album_id(world, most.title), album_id(world, closest.title)
        assert view(world, part)["songCount"] == 1  # a part: its own songs
        found = wait_for(world, target, "deferred")
        assert (found["picked"], found["release_ref"]) == (SEVERAL, "demo:900009521")
        assert (row(world, part) or {}).get("reason", "").startswith("part of ")
        assert view(world, target)["songCount"] == 17
        world.client(client="viewer").ok("star", {"albumId": "sh.al.demo.900009521"})
        assert len(songs(world, target)) == 17 and len(songs(world, part)) == 1
        assert (row(world, target) or {}).get("outcome") == "filled"

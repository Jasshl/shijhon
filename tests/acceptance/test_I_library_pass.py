"""Suite I (continued) - the background check: a paced pass over the whole library, and a
switch to another catalog, against a real Navidrome with the demo catalog's records
replayed.

The check matches every album and writes nothing: an album a release completes is kept
shown complete with its plan, which a view and the album's first use follow without asking
the catalog again. Its catalog requests keep their pace, and it waits while the catalog
rests. A plan whose owned songs changed since is matched again when the album is viewed,
never by the check. Filled albums are reused after a switch to another catalog, never
refilled.

Each test uses albums of its own and does not depend on the others' order (pytest-xdist
may split the module); a run of the check by one test also looks at the others' albums, so
tests assert on their own albums only.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from typing import Any

import pytest

from shijhon.catalog.paced import PacedCatalog
from shijhon.fill.fills import Decision, Fills
from shijhon.fill.library_pass import LibraryPass
from shijhon.fill.report import report
from shijhon.matching.matcher import Matcher
from tests.conftest import NavidromeFactory
from tests.harness.collection import prepare_collection
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.fake_addon import FakeTrack
from tests.harness.library import Album, Track, write_album
from tests.harness.replay import Replay

# What the check finds.
REMASTERED = Album(
    "Neve Ashdown",
    "Northern Letters (Remastered)",
    (Track("Velvet Tides", 11, seconds=67), Track("Crimson Canyon", 17, seconds=24)),
    recording_date="1962",
)
SOUNDTRACK = Album(
    "Uma Okafor",
    "Bright Wolves 2 (Original Motion Picture Soundtrack)",
    (Track("Northern Machines", 11, seconds=84),),
    recording_date="2012",
)
WHOLE = Album(
    "Tag Keeper", "Whole Record", (Track("One", 1), Track("Two", 2)), track_total=2, disc_total=1
)
UNKNOWN = Album("Nobody Known", "Unheard Album", (Track("Only", 1),))
CHECKED = [REMASTERED, SOUNDTRACK, WHOLE, UNKNOWN]
# The pace and the rest.
PACED = [Album(f"Pacer {n}", f"Paced Album {n}", (Track("Only", 1),)) for n in range(3)]
RESTED = Album("Rest Taker", "Rested Album", (Track("Only", 1),))
# A plan whose album changed since: one song of a 13-track album.
CHANGED = Album("Oren Garrow", "Iron Wolves", (Track("Distant Towers", 1, seconds=274),),
                recording_date="2006")  # fmt: skip
# The catalog switch.
SWITCHED = Album(
    "Esme Ashdown", "CRIMSON.", (Track("NORTHERN.", 1, seconds=118),), recording_date="2010"
)
UNMATCHED = Album("Nobody Else", "Another Unheard Album", (Track("Only", 1),))
ALBUMS = [*CHECKED, *PACED, RESTED, CHANGED, SWITCHED, UNMATCHED]


@pytest.fixture(scope="module")
def replay() -> Replay:
    replay = Replay()
    replay.aliases["neve ashdown northern letters (remastered)"] = "tender rivers"
    replay.aliases[f"uma okafor {SOUNDTRACK.title.lower()}"] = "restless voices"
    replay.aliases["esme ashdown crimson."] = "bright canyon"
    for key in ("oren garrow", "oren garrow iron wolves"):
        replay.aliases[key] = "crimson towers"
    return replay


@pytest.fixture(scope="module")
def world(
    navidrome_factory: NavidromeFactory,
    tmp_path_factory: pytest.TempPathFactory,
    replay: Replay,
) -> Iterator[DeliveryWorld]:
    nd = navidrome_factory()
    for album in ALBUMS:
        write_album(nd.music, album)
    nd.scan(full=True)
    fill = {
        "enabled": True,
        "open_budget_seconds": 15,
        "background_pause_seconds": 0,
        "pass_start_seconds": 3600,  # run by hand below
        "pass_requests_per_second": 50,
    }
    with delivery_world(
        nd, tmp_path_factory.mktemp("check"), catalog=replay.catalog(), fill=fill
    ) as w:
        prepare_collection(nd, w.server)
        yield w


def services(world: DeliveryWorld) -> tuple[Fills, LibraryPass]:
    fills, library_pass = world.services.fills, world.services.library_pass
    assert fills is not None and library_pass is not None
    return fills, library_pass


def album_id(world: DeliveryWorld, title: str) -> str:
    found = world.nd.client().ok("search3", {"query": title, "artistCount": 0, "songCount": 0})
    [ident] = [a["id"] for a in found["searchResult3"]["album"] if a["name"] == title]
    return str(ident)


def row(world: DeliveryWorld, album: Album) -> dict[str, Any] | None:
    ident = album_id(world, album.title)

    async def read() -> dict[str, Any] | None:
        found = await world.services.store.fetchone(
            "SELECT outcome, release_ref, reason, plan FROM album_matches"
            " WHERE album_id = ? AND scope = 'demo.xx'",
            [ident],
        )
        return dict(found) if found else None

    return world.server.call(read)


def songs(world: DeliveryWorld, album: Album) -> int:
    answer = world.nd.client().ok("getAlbum", {"id": album_id(world, album.title)})
    return int(answer["album"]["songCount"])


def run_check(world: DeliveryWorld) -> None:
    _, library_pass = services(world)

    async def run() -> None:
        assert await library_pass.run_once() is not None

    world.server.call(run)


def forget(world: DeliveryWorld, album: Album) -> None:
    """The album's match forgotten (whatever another test left): matched anew."""
    ident = album_id(world, album.title)

    async def delete() -> None:
        await world.services.store.execute("DELETE FROM album_matches WHERE album_id = ?", [ident])

    world.server.call(delete)


def paced_requests(world: DeliveryWorld) -> int:
    catalog = services(world)[1].matcher.catalog
    assert isinstance(catalog, PacedCatalog)
    return catalog.requests


def test_the_check_matches_every_album_and_writes_nothing(
    world: DeliveryWorld, replay: Replay
) -> None:
    files = world.placeholder_files()
    run_check(world)
    assert world.placeholder_files() == files  # nothing written
    assert [songs(world, a) for a in CHECKED] == [2, 1, 2, 1]
    expected = {
        REMASTERED.title: ("deferred", "demo:900000021"),
        SOUNDTRACK.title: ("deferred", "demo:900000182"),
        WHOLE.title: ("complete", None),
        UNKNOWN.title: ("none", None),
    }
    for album in CHECKED:
        found = row(world, album)
        assert found is not None, album.title
        assert (found["outcome"], found["release_ref"]) == expected[album.title], album.title
        assert bool(found["plan"]) == (found["outcome"] == "deferred"), album.title
    listed = report(world.app.settings.database_path, everything=True)
    assert "Completed, nothing added yet:" in listed
    assert "Neve Ashdown - Northern Letters (Remastered): from demo:900000021" in listed
    before = paced_requests(world), replay.api_requests
    run_check(world)  # matched once: nothing asked again
    assert (paced_requests(world), replay.api_requests) == before
    # A view shows the album complete from its plan, without asking the catalog.
    viewer = world.client(client="check-viewer")
    album = viewer.ok("getAlbum", {"id": album_id(world, REMASTERED.title)})["album"]
    assert album["songCount"] == 17 and replay.api_requests == before[1]
    # Its first use fills it from the plan (the only request: the song's own lookup).
    track = next(s for s in album["song"] if s["id"].startswith("sh.tr."))
    viewer.ok("star", {"id": track["id"]})
    assert songs(world, REMASTERED) == 17 and replay.api_requests - before[1] <= 1
    assert (row(world, REMASTERED) or {}).get("outcome") == "filled"
    assert [songs(world, a) for a in CHECKED[1:]] == [1, 2, 1]


def test_the_check_keeps_its_pace(world: DeliveryWorld, replay: Replay) -> None:
    _, library_pass = services(world)
    wired = library_pass.matcher.catalog  # the application's own: its setting's pace
    assert isinstance(wired, PacedCatalog) and wired.per_second == 50
    for album in PACED:
        forget(world, album)
    catalog = world.services.catalog
    assert catalog is not None
    library_pass.matcher = Matcher(PacedCatalog(catalog, 4.0))
    start = len(replay.times)
    try:
        run_check(world)
    finally:
        library_pass.matcher = Matcher(wired)
    times = replay.times[start:]
    assert len(times) >= 2 * len(PACED)  # an album search and a track search each
    # Four a second at most: measured where the requests arrive, so over the whole run.
    assert times[-1] - times[0] >= 0.9 * (len(times) - 1) / 4.0
    for album in PACED:
        assert (row(world, album) or {}).get("outcome") == "none"


def test_the_check_waits_while_the_catalog_rests(world: DeliveryWorld, replay: Replay) -> None:
    fills, _ = services(world)
    forget(world, RESTED)
    start = len(replay.times)
    began = time.monotonic()
    fills.resting_until = fills.clock() + 1.0  # an open's catalog failure a moment ago
    run_check(world)
    assert (row(world, RESTED) or {}).get("outcome") == "none"  # matched, not skipped
    assert replay.times[start:] and replay.times[start] - began >= 0.9


def test_a_plan_for_an_album_that_changed_is_matched_again_when_viewed(
    world: DeliveryWorld, replay: Replay
) -> None:
    """A plan remembers the owned songs it was made from (IDs, positions, titles, lengths,
    totals); after a retag it is not followed: the check leaves an album shown complete
    alone, and a view matches it again."""
    ident = album_id(world, CHANGED.title)
    forget(world, CHANGED)
    run_check(world)
    assert (row(world, CHANGED) or {}).get("outcome") == "deferred"

    async def retagged() -> None:  # as if its track number had been changed since
        found = await world.services.store.fetchone(
            "SELECT plan FROM album_matches WHERE album_id = ? AND scope = 'demo.xx'", [ident]
        )
        assert found is not None
        plan = json.loads(found["plan"])
        plan["owned"][0][2] = 7
        await world.services.store.execute(
            "UPDATE album_matches SET plan = ? WHERE album_id = ?", [json.dumps(plan), ident]
        )

    world.server.call(retagged)
    fills, _ = services(world)
    assert not world.server.call(lambda: fills.due(ident))  # the check leaves it alone
    before = replay.api_requests
    viewer = world.client(client="retagger")
    assert viewer.ok("getAlbum", {"id": ident})["album"]["songCount"] == 13  # matched again
    assert replay.api_requests > before
    found = row(world, CHANGED) or {}
    assert (found["outcome"], found["release_ref"]) == ("deferred", "demo:900000296")
    assert json.loads(found["plan"])["owned"][0][2] == 1  # the album as it is now
    assert viewer.request("getAlbum", {"id": ident}, fmt="xml").status_code == 200
    assert songs(world, CHANGED) == 1  # nothing written


def test_a_catalog_switch_reuses_filled_albums(world: DeliveryWorld, replay: Replay) -> None:
    filled, unmatched = album_id(world, SWITCHED.title), album_id(world, UNMATCHED.title)
    viewer = world.client(client="switch-1")
    album = viewer.ok("getAlbum", {"id": filled})["album"]
    if songs(world, SWITCHED) != 14:  # (else: another test filled it)
        track = next(s for s in album["song"] if s["id"].startswith("sh.tr."))
        viewer.ok("star", {"id": track["id"]})  # its first use fills it
    world.client(client="switch-2").ok("getAlbum", {"id": unmatched})
    assert songs(world, SWITCHED) == 14
    placeholders = world.placeholder_rows()
    catalog = world.services.catalog
    assert catalog is not None
    # Another catalog or region: its matches are kept apart.
    other = Fills(
        world.services.store,
        world.services.navidrome,
        world.services.engine,
        Matcher(catalog),
        scope="demo.zz",
    )

    async def fill(ident: str) -> Decision | None:
        return await other.fill(ident)

    before = replay.api_requests
    assert world.server.call(lambda: fill(filled)) is None  # reused, not refilled
    assert replay.api_requests == before and world.placeholder_rows() == placeholders
    decision = world.server.call(lambda: fill(unmatched))  # matched again
    assert decision is not None and decision.outcome == "none"
    assert replay.api_requests > before
    # Its placeholders keep playing: audio is found by ISRC, not through the catalog.

    async def one_placeholder() -> tuple[str, str]:
        found = await world.services.store.fetchone(
            "SELECT song_id, isrc FROM placeholders WHERE release_ref = 'demo:900000117' LIMIT 1"
        )
        assert found is not None
        return str(found["song_id"]), str(found["isrc"])

    song, isrc = world.server.call(one_placeholder)
    addon = world.addon("Switch")
    world.add_source(addon)
    try:
        audio = world.audio("switch")
        addon.add(FakeTrack(isrc=isrc, audio=audio))
        answer = world.client().request("stream", {"id": song})
        assert answer.status_code == 200 and answer.content == world.final_form(song, audio)
    finally:
        world.clear_sources()


def test_the_check_says_when_it_is_running(world: DeliveryWorld) -> None:
    """The dashboard reads it (a run's progress alone cannot tell a stopped run)."""
    fills, library_pass = services(world)
    seen: list[bool] = []
    due = fills.due

    async def watching(album: str, **kwargs: Any) -> bool:
        seen.append(library_pass.running)
        return await due(album, **kwargs)

    fills.due = watching  # type: ignore[method-assign]
    try:
        assert not library_pass.running
        run_check(world)
    finally:
        fills.__dict__.pop("due", None)
    assert seen and all(seen) and not library_pass.running

"""The dashboard's Library page: albums owned in part, shown complete in apps, against a
real Navidrome with the demo catalog's records replayed.

The page says what completing does beside its main switch, and how far the background check
is. Its lists: the albums that need a look (including missing original files), the completed
albums (how many songs are owned, the edition and how it was
chosen, whether songs were added; Change edition and Don't complete until someone uses an
added song) and those not completed (why; Check again, or Complete again for an album an
administrator chose not to complete). Replacing missing songs adds only confirmed
catalog tracks. Tuning settings are under Advanced settings, the inner workings under
Rarely changed.

Each test uses albums of its own and does not depend on the others' order."""

from __future__ import annotations

import copy
import html
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from shijhon.dashboard import library
from shijhon.fill.fills import CHANGED, GROUP_SETTLED, IN_LIBRARY, NOT_COMPLETED, SPLIT
from shijhon.matching.matcher import OTHER_TITLES
from tests.conftest import NavidromeFactory
from tests.harness.collection import prepare_collection
from tests.harness.dashboard import PATH, Browser
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.library import Album, Track, write_album
from tests.harness.navidrome import ADMIN_PASSWORD, ADMIN_USER, NavidromeInstance
from tests.harness.replay import Replay

SCOPE = "demo.xx"
# Two songs of "Salt 2": the catalog has deluxe editions with them too, and the edition
# choice takes the one with the album's very title - the only edition that fits it.
SALT = Album(
    "BrokenMeadow",
    "Salt 2",
    (Track("Burning Engines", 1, seconds=301), Track("Wild Cities", 2, seconds=256)),
    recording_date="1984",
)
# One song each of albums the catalog has twice here: Shijhon picks an edition.
STONES = Album("Jonah Fairbanks", "wild stones", (Track("FROZEN", 1, seconds=194),),
               recording_date="2010")  # fmt: skip
IRON = Album("Oren Garrow", "Iron Wolves", (Track("Distant Towers", 1, seconds=274),),
             recording_date="2006")  # fmt: skip
WOLVES = Album(
    "Uma Okafor",
    "Bright Wolves 2 (Original Motion Picture Soundtrack)",
    (Track("Northern Machines", 11, seconds=84),),
    recording_date="2012",
)
# The catalog's records copied under these IDs (900009xxx: unused by the demo records).
COPIES = {"900000133": "900009133", "900000296": "900009296", "900000182": "900009182"}
PICKED = [STONES, IRON, WOLVES]


def elsewhere(title: str) -> Album:
    """The recording is on two catalog albums, neither with this title: not completed,
    found only on other albums."""
    return Album(
        "Esme Ashdown",
        title,
        (Track("NORTHERN.", 14, seconds=118, isrc="ZZ-SHJ-00-00059"),),
        recording_date="2010",
    )


def owned(artist: str, title: str) -> Album:
    """An owned album no catalog release matches: its row is written by its test."""
    return Album(artist, title, (Track("Quiet Harbor Road", 1, seconds=201),))


ELSEWHERE = elsewhere("Northern Hits")
CHECKED = elsewhere("Northern Hits Two")
UNMATCHED = Album("Fable Lantern", "Quiet Constellation", (Track("Amber Lines", 1),
                  Track("Soft Arc", 3)))  # fmt: skip
SPLIT_ALBUM = owned("Corin Vale", "Tide Tables")
GROUPED = owned("Corin Vale", "Tide Tables (Live)")
SEPARATE = owned("Ines Calder", "Low Winter Sun")
TWICE = owned("Ines Calder", "Low Winter Moon")
HOLDER = owned("Ines Calder", "Low Winter Light")
PART = owned("Jonah Fairbanks", "wild stones (Remastered)")
BUSY = owned("Petra Voss", "Night Signals")
RESTING = elsewhere("Northern Hits Three")
MATCHED = [SALT, *PICKED, ELSEWHERE, CHECKED, UNMATCHED, RESTING]
SEEDED = [SPLIT_ALBUM, GROUPED, SEPARATE, TWICE, HOLDER, PART, BUSY]


def _copy(replay: Replay, source: str, ident: str) -> None:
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


def _search(replay: Replay, term: str, *ids: str) -> None:
    """A recorded search for ``term`` that finds these albums."""
    albums = [
        {k: v for k, v in replay.by_path[f"albums/{i}"]["body"].items() if k != "tracks"}
        for i in ids
    ]
    replay.searches[term] = {
        "name": f"search-{term}",
        "path": "search",
        "status": 200,
        "params": {"term": term},
        "body": {"artists": [], "albums": albums, "songs": []},
    }


def library_replay() -> Replay:
    """The demo records, with Salt 2's editions found by its search and the picked albums
    in two editions each."""
    replay = Replay()
    replay.aliases["brokenmeadow salt 2"] = "restless islands"  # Salt 2 and its deluxes
    for source, ident in COPIES.items():
        _copy(replay, source, ident)
    _search(replay, "jonah fairbanks wild stones", "900000133", "900009133")
    _search(replay, "oren garrow iron wolves", "900000296", "900009296")
    _search(replay, f"uma okafor {WOLVES.title.lower()}", "900000182", "900009182")
    return replay


@contextmanager
def library_world(
    factory: NavidromeFactory,
    tmp: Path,
    albums: list[Album],
    *,
    usage: bool = True,
    agents: bool = False,
    before: Callable[[NavidromeInstance], None] | None = None,
) -> Iterator[DeliveryWorld]:
    """A world with these albums in its library; the background check waits a day, so
    nothing matches behind a test's back. ``usage``: Navidrome's database is read for who
    uses what (an added song can be taken out). ``before``: done with Navidrome before
    Shijhon starts (its accounts, say)."""
    nd = factory()
    for album in albums:
        write_album(nd.music, album)
    nd.scan(full=True)
    if before is not None:
        before(nd)
    fill = {
        "enabled": True,
        "open_budget_seconds": 15,
        "background_pause_seconds": 0,
        "pass_requests_per_second": 50,
        "pass_start_seconds": 86400,
    }
    with delivery_world(
        nd,
        tmp,
        catalog=library_replay().catalog(),
        fill=fill,
        navidrome_database=nd.data / "navidrome.db" if usage else None,
        agents=agents,
    ) as w:
        w.app.dashboard.attempts.limit = 10_000
        prepare_collection(nd, w.server)
        yield w


def view_all(world: DeliveryWorld, albums: list[Album]) -> None:
    """Each album viewed by an app, and waited for until its match is saved."""
    for index, album in enumerate(albums):
        world.client(client=f"viewer-{index}").ok("getAlbum", {"id": album_id(world, album.title)})
    deadline = time.monotonic() + 90
    while any(outcome(world, album) is None for album in albums):
        assert time.monotonic() < deadline, "the albums were not matched"
        time.sleep(0.2)


@pytest.fixture(scope="module")
def world(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[DeliveryWorld]:
    tmp = tmp_path_factory.mktemp("library")
    with library_world(navidrome_factory, tmp, [*MATCHED, *SEEDED]) as w:
        view_all(w, MATCHED)
        yield w


@pytest.fixture
def admin(world: DeliveryWorld) -> Iterator[Browser]:
    browser = Browser(world.server.base_url)
    assert browser.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
    yield browser
    browser.close()


def album_id(world: DeliveryWorld, title: str) -> str:
    found = world.nd.client().ok("search3", {"query": title, "artistCount": 0, "songCount": 0})
    [ident] = [a["id"] for a in found["searchResult3"]["album"] if a["name"] == title]
    return str(ident)


def match(world: DeliveryWorld, album: Album) -> dict[str, Any] | None:
    ident = album_id(world, album.title)

    async def read() -> Any:
        return await world.services.store.fetchone(
            "SELECT * FROM album_matches WHERE album_id = ? AND scope = ?", [ident, SCOPE]
        )

    found = world.server.call(read)
    return dict(found) if found is not None else None


def outcome(world: DeliveryWorld, album: Album) -> str | None:
    found = match(world, album)
    return found["outcome"] if found else None


def seed(world: DeliveryWorld, album: Album, outcome: str, reason: str, **more: Any) -> str:
    """The album's match as an earlier match or decision left it (replacing any it has)."""
    ident = album_id(world, album.title)
    columns = {"release_ref": None, "candidates": "", "owned_songs": 1, **more}

    async def write() -> None:
        await world.services.store.execute(
            "INSERT OR REPLACE INTO album_matches (album_id, scope, outcome, reason,"
            " checked_at, title, artist, release_ref, candidates, owned_songs)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [ident, SCOPE, outcome, reason, time.time(), album.title, album.artist,
             columns["release_ref"], columns["candidates"], columns["owned_songs"]],
        )  # fmt: skip

    world.server.call(write)
    return ident


def forget(world: DeliveryWorld, *albums: Album) -> None:
    async def delete() -> None:
        for album in albums:
            await world.services.store.execute(
                "DELETE FROM album_matches WHERE album_id = ?", [album_id(world, album.title)]
            )

    world.server.call(delete)


def restore(world: DeliveryWorld, album: Album, row: dict[str, Any]) -> None:
    """The album's match as it was (a test that changed it puts it back)."""

    async def write() -> None:
        names = ", ".join(row)
        await world.services.store.execute(
            f"INSERT OR REPLACE INTO album_matches ({names})"  # noqa: S608
            f" VALUES ({', '.join('?' * len(row))})",
            list(row.values()),
        )

    world.server.call(write)


def section(page: str, anchor: str) -> str:
    return page.split(f'id="{anchor}">', 1)[1].split("</section>", 1)[0]


def titles(page: str, anchor: str) -> list[str]:
    return re.findall(r'<span class="cell-title">([^<]+)</span>', section(page, anchor))


def album_row(page: str, title: str) -> str:
    rows = page.split("<tr>")
    found = [row for row in rows if f'<span class="cell-title">{title}</span>' in row]
    assert found, title
    return found[0]


def state_of(page: str, title: str) -> str:
    """The state of the album's match its row's forms carry."""
    found = re.search(r'name="state" value="([^"]+)"', album_row(page, title))
    assert found, title
    return found.group(1)


def act(admin: Browser, world: DeliveryWorld, album: Album, action: str, **fields: str) -> Any:
    """One album's action, as its row's form sends it (with the state the page showed)."""
    page = admin.get("library").text
    sent = {"csrf": admin.csrf(), "list": "completed", "page": "1", "action": action}
    if f'<span class="cell-title">{album.title}</span>' in page:
        found = re.search(r'name="state" value="([^"]+)"', album_row(page, album.title))
        if found:  # (an album whose actions are held has no forms)
            sent["state"] = found.group(1)
    sent.update(fields)
    return admin.post(f"library/album/{album_id(world, album.title)}", sent)


def wait_for_result(world: DeliveryWorld, album: Album, seconds: float = 120) -> library.Job:
    ident = album_id(world, album.title)
    deadline = time.monotonic() + seconds
    jobs = world.app.dashboard.jobs
    while jobs.running(ident) is not None:
        assert time.monotonic() < deadline, "the background action did not finish"
        time.sleep(0.2)
    job = jobs.latest(ident)
    assert job is not None
    return job


def library_files(world: DeliveryWorld) -> list[tuple[str, int, int]]:
    return sorted(
        (str(path.relative_to(world.nd.music)), path.stat().st_size, path.stat().st_mtime_ns)
        for path in world.nd.music.rglob("*")
        if path.is_file()
    )


def placeholders(world: DeliveryWorld, ref: str | None = None) -> int:
    async def count() -> int:
        if ref is None:
            found = await world.services.store.fetchone("SELECT COUNT(*) AS n FROM placeholders")
        else:
            found = await world.services.store.fetchone(
                "SELECT COUNT(*) AS n FROM placeholders WHERE release_ref = ?", [ref]
            )
        assert found is not None
        return int(found["n"])

    return world.server.call(count)


# --- the page ---------------------------------------------------------------------------


def test_the_page_says_what_completing_does_beside_its_switch(admin: Browser) -> None:
    page = admin.get("library").text
    assert "<h1>Library</h1>" in page
    assert "Albums you own part of, shown complete in your apps." in page
    words = page.split('class="completion-words"', 1)[1].split("</div>", 1)[0]
    assert "Complete partly owned albums" in words
    assert "Completing an album means your apps show all of its songs" in words
    assert "The songs you don't own play from your add-ons." in words
    switch = re.search(
        r'<button class="switch" id="fill-enabled" role="switch"[^>]*name="enabled"[^>]*>', page
    )
    assert (
        switch and 'aria-checked="true"' in switch.group(0) and 'value="false"' in switch.group(0)
    )
    # Nothing of what the page had before: no policy, no pass modes, no dry run.
    gone = ("Fill policy", "Library pass", "Dry run", "Would fill", "auto_min_songs",
            "library_pass", "auto_pick", "Keep as is", "Match again", "Wrong edition")  # fmt: skip
    for words in gone:
        assert words not in page, words


def test_the_status_line_counts_the_albums_checked(world: DeliveryWorld, admin: Browser) -> None:
    page = html.unescape(admin.get("library").text)
    found = re.search(
        r'<span class="meter-value">([\d,]+) of ([\d,]+)</span> albums checked: ([\d,]+)'
        r" completed(?: \(([\d,]+) with songs added\))?, ([\d,]+) complete already"
        r"(?:, ([\d,]+) needs? a look)?, ([\d,]+) not completed\.",
        page,
    )
    assert found, page
    checked, albums, completed, _, complete, look, notdone = (
        int((value or "0").replace(",", "")) for value in found.groups()
    )
    store, fills = world.services.store, world.services.fills
    assert fills is not None
    counts = world.server.call(lambda: library.counts(store, fills.scope, None))
    assert (checked, completed, complete, look, notdone) == (
        counts.checked, counts.completed, counts.complete, counts.look, counts.notdone
    )  # fmt: skip
    assert completed >= len(PICKED) + 1 and notdone >= 3 and albums >= checked
    # The background check waits for its first run: when it looks for new albums.
    assert "The background check looks for new albums every 6 hours." in page


def test_the_sidebar_counts_the_albums_that_need_a_look(
    world: DeliveryWorld, admin: Browser
) -> None:
    """On the Library link of every page: how many albums need a look, in words for a
    screen reader; nothing when none does. A part of another album needs nobody."""
    seed(world, SPLIT_ALBUM, "review", SPLIT)
    seed(world, PART, "review", "part of Jonah Fairbanks - wild stones (album x1): there")
    store, fills = world.services.store, world.services.fills
    assert fills is not None
    try:
        listed = world.server.call(lambda: library.look_count(store, fills.scope))
        assert listed >= 1
        words = f"{listed} album{'s need' if listed != 1 else ' needs'} a look"
        page = admin.get("cleanup").text
        links = re.findall(rf'<li><a href="{PATH}/library"[^>]*>(.*?)</a></li>', page)
        assert len(links) == 2 and all(
            f'<span class="nav-count" aria-hidden="true">{listed}</span>'
            f'<span class="visually-hidden">, {words}</span>' in link
            for link in links
        )
    finally:
        forget(world, SPLIT_ALBUM, PART)
    page = admin.get("cleanup").text
    if not world.server.call(lambda: library.look_count(store, fills.scope)):
        assert "a look</span>" not in page and "nav-count" not in page


def test_the_main_switch_is_saved_and_applies_after_a_restart(
    world: DeliveryWorld, admin: Browser
) -> None:
    fills = world.services.fills
    try:
        saved = admin.post(
            "library/settings", {"csrf": admin.csrf(), "form": "main", "enabled": "false"}
        )
        assert saved.status_code == 303 and saved.headers["location"] == f"{PATH}/library"
        page = html.unescape(admin.get("library").text)
        assert "Albums are no longer completed once Shijhon restarts." in page
        assert "Songs already added stay in your library" in page
        words = page.split('class="completion-words"', 1)[1].split("</div>", 1)[0]
        assert "Applies after restart" in words
        # The restart banner names it.
        assert "after Shijhon restarts: Complete partly owned albums (Library)." in page
        switch = re.search(
            r'<button class="switch" id="fill-enabled" role="switch"[^>]*name="enabled"[^>]*>', page
        )
        assert switch and 'aria-checked="false"' in switch.group(0)
        assert world.services.fills is fills  # still running until the restart
    finally:
        admin.post("library/settings", {"csrf": admin.csrf(), "form": "main", "enabled": "true"})
    page_words = html.unescape(admin.get("library").text)
    assert "Complete partly owned albums (Library)" not in page_words  # nothing waits


def test_the_main_switch_is_found_from_the_sidebar(admin: Browser) -> None:
    """The settings search finds the switch by its words and leads to it on the page."""
    found = admin.get("settings/find?q=complete+partly+owned").text
    link = re.search(rf'<li><a href="({PATH}/library[^"]*#([\w-]+))">Complete partly owned', found)
    assert link, found
    assert f'id="{link.group(2)}"' in admin.get("library").text


def test_a_switch_set_by_the_environment_is_locked(
    world: DeliveryWorld, admin: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(world.app, "locked", {"fill": {"enabled": "SHIJHON_FILL__ENABLED"}})
    response = admin.get("library")
    assert response.status_code == 200, response.status_code
    words = response.text.split("completion-row", 1)[1].split("</section>", 1)[0]
    assert "Set by the environment" in words and 'name="enabled"' not in words
    assert re.search(r'<p class="completion-locked" id="fill-enabled">On <span class="tag">', words)


def test_the_tuning_settings_are_in_their_levels(world: DeliveryWorld, admin: Browser) -> None:
    """Under Advanced settings: completed albums in lists and reading track lists again;
    one level deeper, under Rarely changed: matching, background matching and the
    background check's pace."""
    page = admin.get("library").text
    more = page.split('<details class="more-settings"', 1)[1]
    rare = more.split('<details class="more-settings more-rare"', 1)[1]
    first = more.split('<details class="more-settings more-rare"', 1)[0]
    for key in ("complete_lists", "refresh_track_lists"):
        assert f'name="{key}"' in first and f'name="{key}"' not in rare, key
    for key in ("open_budget_seconds", "sync_albums", "sync_seconds", "retry_hours",
                "background_pause_seconds", "pass_start_seconds", "pass_interval_hours",
                "pass_requests_per_second"):  # fmt: skip
        assert f'name="{key}"' in rare, key
    assert "Matching · Background matching · Background check" in rare.split("</summary>", 1)[0]
    fills = world.services.fills
    passing = world.services.library_pass
    assert fills is not None and passing is not None and passing.track_lists is not None
    try:
        saved = admin.submit("library", {"open_budget_seconds": "4,5"}, action="library/settings")
        assert saved.status_code == 303 and fills.budget == 4.5
        saved = admin.submit("library", {"refresh_track_lists": "false"}, action="library/settings")
        assert saved.status_code == 303 and passing.track_lists.enabled is False
        assert "Restart needed" not in admin.get("library").text
    finally:
        admin.submit(
            "library",
            {"open_budget_seconds": "15", "refresh_track_lists": "true"},
            action="library/settings",
        )
    assert passing.track_lists.enabled is True and fills.budget == 15


def test_the_page_says_what_reading_track_lists_again_led_to(
    world: DeliveryWorld, admin: Browser
) -> None:
    store = world.services.store
    now = time.time()
    readings = [  # (release, when read, outcome, added, updated)
        ("demo:q-lists-1", now - 3600, "changed", 2, 1),
        ("demo:q-lists-2", now - 86400, "same", 0, 0),
        ("demo:q-lists-3", now - 40 * 86400, "changed", 7, 7),
        ("demo:q-lists-4", now - 60, "failed", 0, 0),  # not read
    ]

    async def seed_readings() -> None:
        for ref, at, how, added, updated in readings:
            await store.execute(
                "INSERT INTO releases (ref, folder, album_id, title, artist, album_tags, data,"
                " created_at) VALUES (?, ?, ?, 'Listed', 'Lister', '{}', '{}', ?)",
                [ref, f"_shijhon/{ref}", f"album-{ref}", now - 90 * 86400],
            )
            await store.execute(
                "INSERT INTO release_refreshes (ref, checked_at, outcome, added, updated,"
                " left_out) VALUES (?, ?, ?, ?, ?, ?)",
                [ref, at, how, added, updated, 2 if ref.endswith("-2") else 0],
            )

    async def clear() -> None:  # (the readings go with their releases)
        await store.execute("DELETE FROM releases WHERE ref LIKE 'demo:q-lists-%'")

    def line(page: str) -> str:
        found = re.search(r"Reading track lists again, [^<]*\.", page)
        return found.group(0) if found else ""

    assert line(admin.get("library").text) == ""  # nothing added or corrected yet
    world.server.call(seed_readings)
    try:
        # What each release's latest reading led to, taken together (no total over time).
        assert line(admin.get("library").text) == (
            "Reading track lists again, it has added 9 tracks and corrected the length of 8 songs."
        )
        assert admin.submit(
            "library", {"refresh_track_lists": "false"}, action="library/settings"
        ).status_code == 303  # fmt: skip
        assert line(admin.get("library").text) == ""  # off: nothing said
    finally:
        admin.submit("library", {"refresh_track_lists": "true"}, action="library/settings")
        world.server.call(clear)


# --- completed albums ---------------------------------------------------------------------


def test_a_completed_album_says_what_it_owns_its_edition_and_how_it_was_chosen(
    world: DeliveryWorld, admin: Browser
) -> None:
    page = html.unescape(admin.get("library").text)
    completed = section(page, "completed")
    salt, stones = match(world, SALT), match(world, STONES)
    assert salt is not None and stones is not None
    assert (salt["outcome"], salt["picked"], salt["release_ref"]) == (
        "deferred",
        "",
        "demo:900000203",
    )
    assert (stones["outcome"], stones["picked"]) == ("deferred", "several plausible editions")
    row = album_row(completed, SALT.title)
    # The songs owned of the release's, the edition named from its saved plan (its title,
    # year and songs), and how it was chosen.
    assert f'data-label="Owned">{salt["owned_songs"]} of {salt["release_tracks"]}<' in row
    assert salt["owned_songs"] == 2 and salt["release_tracks"] == 13
    assert '<span class="cell-strong">Salt 2, 1984, 13 songs (explicit)</span>' in row
    # (Its title, year and version chose it among the plausible editions; no pick.)
    assert "The edition that fits your files best." in row and "Nothing added yet" in row
    # Its other editions can be chosen: the deluxe ones that have its songs too.
    assert "Change edition" in row and re.search(r'<option value="demo:\d+">Salt 2 \(', row)
    assert 'name="action" value="dont_complete">Don\'t complete' in row
    picked = album_row(completed, STONES.title)
    assert "Shijhon chose it among several that fit." in picked
    assert re.search(r'<option value="demo:9000(00|09)133">wild stones, 2010, 9 songs', picked)
    # Nothing on the page asks the catalog for an album's own edition: it is named from the
    # plan, whatever the catalog answers now.
    assert "Unknown edition" not in completed


def test_only_albums_i_can_still_change(world: DeliveryWorld, admin: Browser) -> None:
    """The switch keeps the albums whose edition can still be changed, whoever chose it:
    here nothing is added to any, so every completed album stays."""
    page = admin.get("library?changeable=1").text
    shown = titles(page, "completed")
    assert set(shown) >= {album.title for album in PICKED} and SALT.title in shown
    assert "Only albums I can still change" in page
    assert re.search(
        r'<button class="switch" role="switch" aria-checked="true"[^>]*name="changeable"', page
    )
    # The search and the forms keep the filter; the switch turns it off.
    found = admin.get("library?changeable=1&q=wolves").text
    assert set(titles(found, "completed")) == {IRON.title, WOLVES.title}
    assert '<input type="hidden" name="changeable" value="1">' in found
    assert 'name="changeable" value=""' in found
    assert "No completed album you can still change" not in found
    nothing = admin.get("library?changeable=1&q=nosuchalbumhere").text
    assert "No completed album you can still change matches “nosuchalbumhere”" in nothing
    everything = admin.get("library").text
    assert SALT.title in titles(everything, "completed")
    assert 'name="changeable" value="1"' in everything


def test_change_edition_of_an_album_nothing_was_added_to_changes_only_its_match(
    world: DeliveryWorld, admin: Browser
) -> None:
    before = match(world, STONES)
    assert before is not None and before["outcome"] == "deferred"
    other = "demo:900009133" if before["release_ref"] == "demo:900000133" else "demo:900000133"
    files, count = library_files(world), placeholders(world)
    try:
        started = act(admin, world, STONES, "change_edition", release=other)
        assert started.status_code == 303
        assert started.headers["location"] == f"{PATH}/library?completed=1#completed"
        assert "Changing Jonah Fairbanks \u2013 wild stones to" in html.unescape(
            admin.get("library").text
        )
        job = wait_for_result(world, STONES)
        assert job.ok, job.message
        assert "is shown complete with" in job.message
        assert "Its missing songs are added when one of them is used." in job.message
        after = match(world, STONES)
        assert after is not None
        assert (after["outcome"], after["release_ref"], after["picked"]) == ("deferred", other, "")
        assert CHANGED in after["reason"]
        assert library_files(world) == files and placeholders(world) == count  # no files
        row = album_row(admin.get("library").text, STONES.title)
        assert "An administrator chose it." in row
        # An edition the album does not list, or the one it has: refused, nothing started.
        act(admin, world, STONES, "change_edition", release="demo:999999999")
        assert "choose one of the other editions listed for it" in admin.get("library").text
        act(admin, world, STONES, "change_edition", release=other)
        assert "choose one of the other editions listed for it" in admin.get("library").text
        assert world.app.dashboard.jobs.running(album_id(world, STONES.title)) is None
    finally:
        restore(world, STONES, before)


def test_dont_complete_an_album_nothing_was_added_to_is_done_at_once(
    world: DeliveryWorld, admin: Browser
) -> None:
    before = match(world, IRON)
    assert before is not None and before["outcome"] == "deferred"
    files = library_files(world)
    try:
        answer = act(admin, world, IRON, "dont_complete")
        assert answer.status_code == 303
        page = html.unescape(admin.get("library").text)
        assert "Oren Garrow \u2013 Iron Wolves is left with its own songs." in page
        assert "Complete again undoes it." in page
        after = match(world, IRON)
        assert after is not None
        assert (after["outcome"], after["reason"], after["plan"]) == ("kept", NOT_COMPLETED, None)
        assert IRON.title not in titles(page, "completed")
        row = album_row(section(page, "not-completed"), IRON.title)
        assert "You chose not to complete it" in row
        assert 'name="action" value="complete_again">Complete again' in row
        assert 'value="check_again"' not in row and library_files(world) == files
        # Complete again: matched again now, picked and shown complete as before.
        sent = {"csrf": admin.csrf(), "list": "notdone", "page": "1", "action": "complete_again",
                "state": state_of(page, IRON.title)}  # fmt: skip
        admin.post(f"library/album/{album_id(world, IRON.title)}", sent)
        job = wait_for_result(world, IRON)
        assert job.ok and "is completed now" in job.message, job.message
        assert "Shijhon chose its edition among several that fit." in job.message
        again = match(world, IRON)
        assert again is not None and again["outcome"] == "deferred"
        assert (again["release_ref"], again["picked"]) == (before["release_ref"], before["picked"])
        assert library_files(world) == files
    finally:
        restore(world, IRON, before)


def test_an_album_with_songs_added_keeps_them_once_one_is_used(
    world: DeliveryWorld, admin: Browser
) -> None:
    """Its songs added (as a first use adds them), the album says so and offers its actions
    while Shijhon knows of no use; once one of its songs is used, the actions are held with
    the reason. Unused, Don't complete takes the added songs out by the cleanup's checks."""
    ident = album_id(world, WOLVES.title)
    before = match(world, WOLVES)
    assert before is not None and before["outcome"] == "deferred"
    fills = world.services.fills
    assert fills is not None
    world.server.call(lambda: fills.fill_album(ident, "a test's first use"), timeout=120)
    filled = match(world, WOLVES)
    assert filled is not None and filled["outcome"] == "filled"
    ref = str(filled["release_ref"])
    assert placeholders(world, ref) == 18
    store = world.services.store

    async def used(at: float | None) -> None:
        await store.execute(
            "UPDATE placeholders SET last_used_at = ? WHERE release_ref = ?", [at, ref]
        )

    try:
        row = album_row(admin.get("library").text, WOLVES.title)
        assert "Songs added" in row and "Edition fixed" not in row
        assert 'value="dont_complete"' in row and "Change edition" in row
        assert WOLVES.title in titles(admin.get("library?changeable=1").text, "completed")
        world.server.call(lambda: used(time.time()))
        row = album_row(admin.get("library").text, WOLVES.title)
        assert "Edition fixed: an added song was played or downloaded" in row
        assert "Songs added<" not in row
        assert 'value="dont_complete"' not in row and "Change edition" not in row
        # Only albums I can still change leaves it out; the others stay.
        changeable = titles(admin.get("library?changeable=1").text, "completed")
        assert WOLVES.title not in changeable and IRON.title in changeable
        # The page's forms are not all: the action itself is refused as well.
        act(admin, world, WOLVES, "dont_complete")
        job = wait_for_result(world, WOLVES)
        assert not job.ok and "stays completed: songs added to it are in use" in job.message
        assert placeholders(world, ref) == 18 and outcome(world, WOLVES) == "filled"
        # Nobody has: they are taken out, and the album is left with its own songs.
        world.server.call(lambda: used(None))
        world.server.call(
            lambda: store.execute("DELETE FROM seen_uses WHERE release_ref = ?", [ref])
        )
        act(admin, world, WOLVES, "dont_complete")
        job = wait_for_result(world, WOLVES)
        assert job.ok, job.message
        assert "is left with its own songs. The 18 songs added to it were taken out." in job.message
        assert placeholders(world, ref) == 0 and outcome(world, WOLVES) == "kept"
        assert not world.server.call(
            lambda: store.fetchone("SELECT 1 FROM releases WHERE ref = ?", [ref])
        )
    finally:
        if outcome(world, WOLVES) == "filled":
            world.server.call(lambda: used(None))
        restore(world, WOLVES, before if outcome(world, WOLVES) != "filled" else filled)


def test_songs_added_without_usage_records_are_held(
    world: DeliveryWorld, admin: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without Navidrome's records of who uses what, Shijhon cannot tell whether an added
    song was used: the album's actions are held, and said why."""
    ident = album_id(world, SALT.title)
    cleanup = world.services.cleanup
    assert cleanup is not None
    monkeypatch.setattr(cleanup, "usage", None)

    async def as_filled(how: str) -> None:  # (the album's songs as if added; nothing written)
        if how == "add":
            await world.services.store.execute(
                "INSERT INTO releases (ref, folder, album_id, owned_album_id, title, artist,"
                " album_tags, data, created_at) VALUES ('demo:q-held', 'q-held', ?, ?,"
                " 'Salt 2', 'BrokenMeadow', '{}', '{}', ?)",
                [ident, ident, time.time()],
            )
        else:
            await world.services.store.execute("DELETE FROM releases WHERE ref = 'demo:q-held'")

    world.server.call(lambda: as_filled("add"))
    try:
        row = album_row(html.unescape(admin.get("library").text), SALT.title)
        assert "Songs added" in row
        assert "the cleanup's usage records are not set up" in row
        assert 'value="dont_complete"' not in row
        act(admin, world, SALT, "dont_complete")
        assert "Shijhon cannot see whether anyone uses its songs" in admin.get("library").text
        assert world.app.dashboard.jobs.running(ident) is None
    finally:
        world.server.call(lambda: as_filled("remove"))
    assert outcome(world, SALT) == "deferred"


def test_parts_of_an_album_are_said_on_its_row(world: DeliveryWorld, admin: Browser) -> None:
    stones = album_id(world, STONES.title)
    seed(world, PART, "review", f"part of Jonah Fairbanks - wild stones (album {stones}):"
         " shown complete there", release_ref="demo:900000133")  # fmt: skip
    try:
        page = html.unescape(admin.get("library").text)
        row = album_row(section(page, "completed"), STONES.title)
        assert f"Also plays your songs from “{PART.title}”." in row
        # A part needs nobody, and is no list's: it is said on its album's row only.
        assert PART.title not in re.findall(r'<span class="cell-title">([^<]+)</span>', page)
        sent = {"csrf": admin.csrf(), "list": "look", "page": "1", "action": "check_again"}
        admin.post(f"library/album/{album_id(world, PART.title)}", sent)
        assert "is part of another album's release: act on that album." in html.unescape(
            admin.get("library").text
        )
    finally:
        forget(world, PART)


# --- needs a look -------------------------------------------------------------------------


def test_needs_a_look_is_shown_only_when_it_holds_albums(
    world: DeliveryWorld, admin: Browser
) -> None:
    store, fills = world.services.store, world.services.fills
    assert fills is not None
    if not world.server.call(lambda: library.look_count(store, fills.scope)):
        assert 'id="look"' not in admin.get("library").text
    seed(world, SPLIT_ALBUM, "review", SPLIT)
    try:
        page = html.unescape(admin.get("library").text)
        look = section(page, "look")
        assert '<h2 id="look-title">Needs a look</h2>' in look
        assert "Review missing songs or check why an album couldn't be completed." in look
        row = album_row(look, SPLIT_ALBUM.title)
        assert "Navidrome kept the added songs apart from this album" in row
        assert "Try again, or leave the album with only its own songs." in row
        # One action per row; both for the albums ticked.
        assert row.count('name="action"') == 1 and 'value="check_again">Check again' in row
    finally:
        forget(world, SPLIT_ALBUM)


def test_library_repair_keeps_the_album_and_its_playlist_entries(
    navidrome_factory: NavidromeFactory, tmp_path: Path
) -> None:
    with library_world(navidrome_factory, tmp_path, [SALT]) as w:
        view_all(w, [SALT])
        ident = album_id(w, SALT.title)
        fills = w.services.fills
        assert fills
        w.server.call(lambda: fills.fill_album(ident, "first use"), timeout=120)
        ref = str((match(w, SALT) or {})["release_ref"])
        count = placeholders(w, ref)
        assert count > 0
        for path in (w.nd.music / SALT.relative_folder).glob("*.flac"):
            path.unlink()
        w.nd.scan(full=True)
        assert w.server.call(lambda: fills.note_files(ident, ref, True))
        native = w.nd.client()
        songs = native.ok("getAlbum", {"id": ident})["album"]["song"]
        assert len(songs) == count
        survivor = songs[0]["id"]
        playlist = native.ok("createPlaylist", {"name": "Survivor", "songId": survivor})["playlist"]
        browser = Browser(w.server.base_url)
        try:
            assert browser.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
            page = browser.get("library?q=Salt").text
            row = album_row(section(page, "look"), SALT.title)
            assert SALT.artist in row and f"{count} songs available" in row
            assert "2 missing songs" in row
            assert all(t.title in row for t in SALT.tracks)
            assert "dont_complete" not in row and "check_again" not in row
            assert 'value="keep_as_is"' in row and 'value="repair_missing"' in row
            snapshot = re.search(r'name="snapshot" value="([^"]+)"', row)
            assert snapshot
            assert act(browser, w, SALT, "keep_as_is", list="look").status_code == 303
            page = browser.get("library").text
            assert 'id="look"' not in page
            kept = album_row(section(page, "not-completed"), SALT.title)
            assert "Kept as is" in kept and 'value="review_again"' in kept
            assert w.server.call(lambda: fills.note_files(ident, ref, True))
            assert w.server.call(lambda: library.look_count(w.services.store, fills.scope)) == 0
            assert placeholders(w, ref) == count
            assert act(browser, w, SALT, "review_again", list="notdone").status_code == 303
            assert w.server.call(lambda: library.look_count(w.services.store, fills.scope)) == 1
            for value, expected in [("stale", False), (snapshot[1], True)]:
                reply = act(browser, w, SALT, "repair_missing", list="look", snapshot=value)
                assert reply.status_code == 303
                job = wait_for_result(w, SALT)
                assert job.ok == expected, job.message
                assert placeholders(w, ref) == count + (2 if expected else 0)
                if not expected:
                    same = album_row(browser.get("library").text, SALT.title)
                    assert "changed since the page was loaded" in same
            assert outcome(w, SALT) == "filled"
            page = browser.get("library").text
            assert 'id="look"' not in page and "Replaced 2 missing songs" in page
            completed = album_row(section(page, "completed"), SALT.title)
            assert "Catalog only" in completed and "dont_complete" not in completed
            assert SALT.title not in browser.get("library?changeable=1").text
            entries = native.ok("getPlaylist", {"id": playlist["id"]})["playlist"]["entry"]
            assert [song["id"] for song in entries] == [survivor]
        finally:
            browser.close()


def test_each_album_that_needs_a_look_asks_one_question(
    world: DeliveryWorld, admin: Browser
) -> None:
    holder = album_id(world, HOLDER.title)
    store = world.services.store

    async def releases(how: str) -> None:
        if how == "add":
            await store.execute(
                "INSERT INTO releases (ref, folder, album_id, owned_album_id, title, artist,"
                " album_tags, data, created_at) VALUES ('demo:q-owned', 'q-owned', ?, ?,"
                " 'Low Winter', 'Ines Calder', '{}', '{}', ?)",
                [holder, holder, time.time()],
            )
            await store.execute(
                "INSERT INTO releases (ref, folder, album_id, title, artist, album_tags, data,"
                " created_at) VALUES ('demo:q-catalog', 'q-catalog', 'catalog-album',"
                " 'Low Winter Sun', 'Ines Calder', '{}', '{}', ?)",
                [time.time()],
            )
        else:
            await store.execute(
                "DELETE FROM releases WHERE ref IN ('demo:q-owned', 'demo:q-catalog')"
            )

    world.server.call(lambda: releases("add"))
    seed(world, HOLDER, "filled", "", release_ref="demo:q-owned")
    seed(world, TWICE, "review", IN_LIBRARY, release_ref="demo:q-owned")
    seed(world, SEPARATE, "review", IN_LIBRARY, release_ref="demo:q-catalog")
    seed(world, GROUPED, "review", GROUP_SETTLED)
    try:
        look = section(html.unescape(admin.get("library").text), "look")
        twice = album_row(look, TWICE.title)
        assert "Another album of yours is completed from the same release" in twice
        assert f"“{HOLDER.title}” uses the release that fits this album too" in twice
        assert "choose Don't complete for" in twice and 'value="dont_complete"' in twice
        separate = album_row(look, SEPARATE.title)
        assert "The release is already in your library as a separate album" in separate
        assert "can't be merged without changing song IDs" in separate
        assert separate.count('name="action"') == 1 and 'value="dont_complete"' in separate
        grouped = album_row(look, GROUPED.title)
        assert "Another album of yours with this name has its own match" in grouped
        assert 'value="check_again"' in grouped
        # Don't complete: done at once; the album leaves the list for Not completed.
        sent = {"csrf": admin.csrf(), "list": "look", "page": "1", "action": "dont_complete",
                "state": state_of(look, SEPARATE.title)}  # fmt: skip
        answer = admin.post(f"library/album/{album_id(world, SEPARATE.title)}", sent)
        assert answer.headers["location"] == f"{PATH}/library?look=1#look"
        page = html.unescape(admin.get("library").text)
        assert "Ines Calder \u2013 Low Winter Sun is left with its own songs." in page
        assert outcome(world, SEPARATE) == "kept"
        assert SEPARATE.title in titles(page, "not-completed")
    finally:
        forget(world, HOLDER, TWICE, SEPARATE, GROUPED)
        world.server.call(lambda: releases("remove"))


def test_check_again_of_an_album_that_needs_a_look_adds_no_files(
    world: DeliveryWorld, admin: Browser
) -> None:
    seed(world, SPLIT_ALBUM, "review", SPLIT)
    files = library_files(world)
    try:
        look = section(admin.get("library").text, "look")
        sent = {"csrf": admin.csrf(), "list": "look", "page": "1", "action": "check_again",
                "state": state_of(look, SPLIT_ALBUM.title)}  # fmt: skip
        admin.post(f"library/album/{album_id(world, SPLIT_ALBUM.title)}", sent)
        assert "No songs are added until one is used." in admin.get("library").text
        job = wait_for_result(world, SPLIT_ALBUM)
        # No release of the made-up catalog matches it: not completed now.
        assert not job.ok and "is not completed: no matching release." in job.message
        assert outcome(world, SPLIT_ALBUM) == "none" and library_files(world) == files
    finally:
        forget(world, SPLIT_ALBUM)


# --- not completed ------------------------------------------------------------------------


def test_albums_not_completed_say_why(world: DeliveryWorld, admin: Browser) -> None:
    page = html.unescape(admin.get("library").text)
    found = section(page, "not-completed")
    assert "Shijhon checks unmatched albums again" in found
    assert "add missing songs to your library" in found
    elsewhere_row = album_row(found, ELSEWHERE.title)
    assert (match(world, ELSEWHERE) or {})["reason"] == OTHER_TITLES
    assert "Found only on other albums" in elsewhere_row
    assert "such as a compilation" in elsewhere_row
    assert 'value="check_again">Check again' in elsewhere_row
    unmatched = album_row(found, UNMATCHED.title)
    assert "No matching release" in unmatched and 'data-label="Owned">2 songs' in unmatched
    seed(world, BUSY, "failed", "unavailable", owned_songs=1)
    try:
        failed = album_row(section(html.unescape(admin.get("library").text), "not-completed"),
                           BUSY.title)  # fmt: skip
        assert "The match failed" in failed and "Shijhon tries again by itself." in failed
        assert 'value="check_again"' in failed
    finally:
        forget(world, BUSY)


def test_check_again_adds_no_files(world: DeliveryWorld, admin: Browser) -> None:
    files, count = library_files(world), placeholders(world)
    page = admin.get("library").text
    sent = {"csrf": admin.csrf(), "list": "notdone", "page": "2", "action": "check_again",
            "state": state_of(page, CHECKED.title)}  # fmt: skip
    started = admin.post(f"library/album/{album_id(world, CHECKED.title)}", sent)
    assert started.headers["location"] == f"{PATH}/library?notdone=2#not-completed"
    job = wait_for_result(world, CHECKED)
    assert not job.ok and job.checked
    assert "is not completed: found only on other albums." in job.message
    assert outcome(world, CHECKED) == "none"
    assert library_files(world) == files and placeholders(world) == count


def test_an_action_that_is_not_for_the_album_is_refused(
    world: DeliveryWorld, admin: Browser
) -> None:
    for action_name, words in (
        ("complete_again", "Complete again is for albums an administrator chose not to complete."),
        ("check_again", "Check again is for albums that are not completed or need a look."),
        ("fill", "Choose Change edition, Don't complete, Check again or Complete again."),
    ):
        act(admin, world, SALT, action_name)
        assert words in html.unescape(admin.get("library").text), action_name
    act(admin, world, ELSEWHERE, "change_edition", release="demo:900000101")
    assert "Change edition is for completed albums." in html.unescape(admin.get("library").text)
    assert outcome(world, SALT) == "deferred" and outcome(world, ELSEWHERE) == "none"


def test_a_match_changed_since_the_page_was_loaded_is_left_as_it_is(
    world: DeliveryWorld, admin: Browser
) -> None:
    before = match(world, IRON)
    assert before is not None
    page = admin.get("library").text
    shown = state_of(page, IRON.title)
    try:
        world.server.call(
            lambda: world.services.store.execute(
                "UPDATE album_matches SET reason = 'another reason' WHERE album_id = ?",
                [album_id(world, IRON.title)],
            )
        )
        act(admin, world, IRON, "dont_complete", state=shown)
        assert "its match has changed" in html.unescape(admin.get("library").text)
        assert outcome(world, IRON) == "deferred"
    finally:
        restore(world, IRON, before)


def test_one_action_at_a_time_for_an_album(world: DeliveryWorld, admin: Browser) -> None:
    ident = album_id(world, ELSEWHERE.title)
    jobs = world.app.dashboard.jobs
    job = jobs.claim(ident, ELSEWHERE.title, "check_again")
    assert job is not None
    try:
        page = admin.get("library").text
        row = album_row(page, ELSEWHERE.title)
        assert "Checking again since" in row and 'value="check_again"' not in row
        assert "data-running" in page  # the page's script follows it
        act(admin, world, ELSEWHERE, "check_again")
        assert "is busy with the last action" in admin.get("library").text
    finally:
        jobs.drop(job)
    assert outcome(world, ELSEWHERE) == "none"
    # Nothing under way: the page's script has nothing to follow.
    assert not jobs.any_running() and "data-running" not in admin.get("library").text


def test_checking_again_waits_for_the_catalogs_rest(world: DeliveryWorld, admin: Browser) -> None:
    fills = world.services.fills
    assert fills is not None
    fills.resting_until = fills.clock() + 600
    try:
        act(admin, world, RESTING, "check_again")
        page = admin.get("library").text
        assert "is not checked again now: the catalog is resting" in page
        assert "The background check waits: the catalog is resting after errors" in page
        assert world.app.dashboard.jobs.running(album_id(world, RESTING.title)) is None
    finally:
        fills.resting_until = 0.0


def test_a_page_past_the_end_shows_the_last_one(admin: Browser) -> None:
    for page in ("999", str(10**20), "abc"):
        for name in ("completed", "notdone", "look"):
            response = admin.get(f"library?{name}={page}")
            assert response.status_code == 200
            assert "No completed albums yet" not in response.text
            assert 'class="cell-title"' in response.text


def test_actions_need_the_session_token(world: DeliveryWorld, admin: Browser) -> None:
    ident = album_id(world, IRON.title)
    endpoint = f"library/album/{ident}"
    assert admin.get(endpoint).status_code == 405
    assert admin.post(endpoint, {"action": "dont_complete", "csrf": "x"}).status_code == 403
    assert admin.post(endpoint, {"action": "dont_complete"}).status_code == 403
    other = Browser(world.server.base_url)
    try:
        anonymous = other.post(endpoint, {"action": "dont_complete"})
        assert anonymous.status_code == 303 and f"{PATH}/sign-in" in anonymous.headers["location"]
    finally:
        other.close()
    assert outcome(world, IRON) == "deferred"


@pytest.mark.parametrize(
    "path",
    ["library/policy", "library/pass", "library/review/x", "library/no-match/x",
     "library/change/x"],
)  # fmt: skip
def test_the_old_actions_are_gone(admin: Browser, path: str) -> None:
    answer = admin.post(path, {"csrf": admin.csrf(), "action": "keep"})
    assert answer.status_code in (404, 405), (path, answer.status_code)

"""Splits an administrator confirms (owner, 2026-12-06), against a real Navidrome: an album
held because no source confirmed the separate artists of its joined text is offered with
the text cut at its separators; confirmed, every song of it - library files and Shijhon's
placeholders - gets the list of album artists as the album pass gives one, recorded with
the source "owner"; later passes keep it (a song added since gets it too) and turning the
setting off takes it back. Nothing is written without the confirmation, a band's name
included.
"""

from __future__ import annotations

import json
import signal
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import anyio
import pytest

from shijhon.artist_lists.repair import OWN_LIST_DIFFERS, OWNER, Proposal
from tests.acceptance.test_album_artist_lists import (
    ROOT,
    album_of,
    album_songs,
    edited,
    links_for,
    people,
    raw_tags,
    record_release,
    world_for,
)
from tests.harness.engine import catalog_release
from tests.harness.library import Album, Track, write_album
from tests.harness.navidrome import NavidromeInstance

pytestmark = pytest.mark.anyio

RECORD = "SELECT * FROM album_artist_lists WHERE album_id = ?"


async def test_a_confirmed_split_is_written_kept_by_later_passes_and_taken_back_when_off(
    navidrome: NavidromeInstance, tmp_path: Path
) -> None:
    joined, names = "MIRO VANTE, Selka, Ondrew", ["MIRO VANTE", "Selka", "Ondrew"]
    band = "Salt, Ash & Ember"
    shared = Album(
        joined, "Glass Hours", (Track("Hour One", 1), Track("Hour Two", 2)), folder="owner/a"
    )
    embers = Album(band, "Embers", (Track("Ember One", 1),), folder="owner/b")
    alone = Album("Lumen Vale", "Alone", (Track("Alone One", 1),), folder="owner/c")
    paths = write_album(navidrome.music, shared)
    band_paths = write_album(navidrome.music, embers)
    write_album(navidrome.music, alone)
    navidrome.scan(targets=["owner/a", "owner/b", "owner/c"])
    album_id, band_id = album_of(navidrome, "owner/a"), album_of(navidrome, "owner/b")
    tags = {p.name: raw_tags(p) for p in [*paths, *band_paths]}
    # Its missing third song filled in from a release that lists no artists of its own.
    release = catalog_release("own-a", "Glass Hours", joined, 3)
    async with world_for(navidrome, tmp_path, {}) as world:
        store = world.parts.store
        owned = await world.parts.engine.owned_album(album_id)
        made = await world.parts.engine.materialize(
            release, owned_album_id=album_id, links=links_for(release, owned.songs)
        )
        placeholder = made.created[release.tracks[2].ref]
        await record_release(world.parts, band_id, "Embers", band, (band,))
        await world.lists.once()
        held = await store.fetchone(RECORD, [album_id])
        offered = await world.lists.proposals()
        # Offered is not written: the band's name waits for a confirmation too.
        untouched = {p.name: raw_tags(p) for p in [*paths, *band_paths]}
        title = await world.lists.shown(album_id, joined)
        done = await world.lists.confirm(album_id, joined)
        record = await store.fetchone(RECORD, [album_id])
        written = {p.name: raw_tags(p) for p in paths}
        listed = await world.parts.engine.placeholder_row(placeholder)
        after = album_songs(navidrome, album_id)
        detail = navidrome.client().ok("getAlbum", {"id": album_id})["album"]
        offered_after = await world.lists.proposals()
        # A later pass, its retry due: nothing asked again, the list kept.
        await store.execute("UPDATE album_artist_lists SET retry_at = 0")
        again = await world.lists.once()
        kept = await store.fetchone(RECORD, [album_id])
        unchanged = {p.name: raw_tags(p) for p in paths}
        # A song added to the album since gets the confirmed list from the next pass.
        added = write_album(navidrome.music, replace(shared, tracks=(Track("Hour Four", 4),)))
        navidrome.scan(targets=["owner/a"])
        await world.lists.once()
        grown = album_songs(navidrome, album_id)
        # Turned off: taken back like any other list.
        world.lists.enabled = False
        await world.lists.once()
        undone = await world.parts.engine.placeholder_row(placeholder)
    assert (held["state"], held["reason"]) == ("held", "no_list")
    assert offered == [  # (by artist)
        Proposal(album_id, joined, tuple(names), "no_list"),
        Proposal(band_id, band, ("Salt", "Ash", "Ember"), "one_artist"),
    ]
    assert untouched == tags
    assert title == "Glass Hours"
    assert (done.state, done.names, done.title, done.given) == (
        "written",
        tuple(names),
        "Glass Hours",
        3,
    )
    assert (record["state"], record["source"]) == ("written", OWNER)
    assert json.loads(record["names"]) == names
    for path in paths:  # (the album artists list alone)
        assert written[path.name] == {**tags[path.name], "albumartists": names}, path.name
    assert json.loads(listed["tags"])["albumartists"] == names
    assert len(after) == 3
    for song in after.values():
        assert people(song, "albumartist") == names
        assert song["albumArtist"] == joined
    assert [a["name"] for a in detail["artists"]] == names
    assert [p.album_id for p in offered_after] == [band_id]  # (still only offered)
    assert (kept["state"], kept["source"]) == ("written", OWNER)
    assert again.album_sources.get(OWNER, 0) == 0  # (nothing left to give)
    assert unchanged == written
    assert people(grown["Hour Four"], "albumartist") == names
    for path in band_paths:
        assert raw_tags(path) == tags[path.name]
    for path in paths:
        assert raw_tags(path) == tags[path.name], path.name
    assert raw_tags(added[0]).get("albumartists") is None
    assert "albumartists" not in json.loads(undone["tags"])


async def test_only_an_album_offered_as_it_was_is_confirmed(
    navidrome: NavidromeInstance, tmp_path: Path
) -> None:
    """Not an album whose text changed, one held for a catalog that failed, one the pass is
    about to ask about again, nor a text without a separator: nothing is written."""
    joined = "7rune & Calla Mer"
    album = Album(joined, "Grey Rooms", (Track("Room One", 1),), folder="stale/a")
    paths = write_album(navidrome.music, album)
    navidrome.scan(targets=["stale/a"])
    album_id = album_of(navidrome, "stale/a")
    tags = {p.name: raw_tags(p) for p in paths}
    async with world_for(navidrome, tmp_path, {}) as world:
        store = world.parts.store
        await world.lists.once()
        assert [p.names for p in await world.lists.proposals() if p.album_id == album_id] == [
            ("7rune", "Calla Mer")
        ]
        other = await world.lists.confirm(album_id, "7rune & Calla Mar")
        # Matched with a release since it was offered: decided again first, not confirmed.
        await record_release(world.parts, album_id, "Grey Rooms", joined, (), ref="cat:grey")
        matched = await world.lists.confirm(album_id, joined)
        await store.execute("DELETE FROM releases WHERE folder = '_shijhon/cat:grey'")
        await store.execute("UPDATE album_artist_lists SET retry_at = 0")
        due = [p for p in await world.lists.proposals() if p.album_id == album_id]
        await store.execute(
            "UPDATE album_artist_lists SET state = 'failed', reason = 'catalog', retry_at = 1e12"
        )
        failed = [p for p in await world.lists.proposals() if p.album_id == album_id]
        refused = await world.lists.confirm(album_id, joined)
        world.lists.enabled = False
        off = await world.lists.proposals()
    assert other.state == "stale"
    assert matched.state == "stale"
    assert due == [] and failed == [] and off == []
    assert refused.state == "stale"
    for path in paths:
        assert raw_tags(path) == tags[path.name]


async def held_album(
    navidrome: NavidromeInstance, tmp_path: Path, album: Album
) -> tuple[list[Path], str]:
    """An album's files, scanned, and the album held by a first pass (no list known)."""
    paths = write_album(navidrome.music, album)
    navidrome.scan(targets=[album.relative_folder])
    album_id = album_of(navidrome, album.relative_folder)
    async with world_for(navidrome, tmp_path, {}) as world:
        await world.lists.once()
        record = await world.parts.store.fetchone(RECORD, [album_id])
    assert (record["state"], record["reason"]) == ("held", "no_list")
    return paths, album_id


@pytest.mark.parametrize("fmt", ["mp3", "m4a"])
async def test_a_confirmed_split_round_trips_in_other_formats(
    navidrome: NavidromeInstance, tmp_path: Path, fmt: str
) -> None:
    joined, names = f"Tarra Venn & Olo Brisk {fmt}", ["Tarra Venn", f"Olo Brisk {fmt}"]
    album = Album(
        joined,
        f"Low Tide {fmt}",
        (Track("Tide One", 1), Track("Tide Two", 2)),
        fmt=fmt,  # type: ignore[arg-type]
        folder=f"formats/{fmt}",
    )
    paths, album_id = await held_album(navidrome, tmp_path, album)
    tags = {p.name: raw_tags(p) for p in paths}
    async with world_for(navidrome, tmp_path, {}) as world:
        done = await world.lists.confirm(album_id, joined)
        written = {p.name: raw_tags(p) for p in paths}
        detail = navidrome.client().ok("getAlbum", {"id": album_id})["album"]
        shown = album_songs(navidrome, album_id)
        world.lists.enabled = False
        await world.lists.once()
        back = album_songs(navidrome, album_id)
    assert done.state == "written"
    for path in paths:  # (the format's album artists list added, nothing else changed)
        before, after = tags[path.name], written[path.name]
        added = {k: v for k, v in after.items() if before.get(k) != v}
        assert added and all(v == names for v in added.values()), (path.name, added)
        assert set(before) <= set(after), path.name
        assert raw_tags(path) == tags[path.name], path.name
    assert [a["name"] for a in detail["artists"]] == names
    assert all(people(s, "albumartist") == names for s in shown.values())
    assert all(people(s, "albumartist") == [joined] for s in back.values())


async def test_the_recovery_waits_for_a_confirmation_under_way(
    navidrome: NavidromeInstance, tmp_path: Path
) -> None:
    """A pass that starts (its recovery first) while a confirmation's write is under way
    waits for it: the write is not taken for one a stop interrupted."""
    joined, names = "Quen Darro & Ilis Moor", ["Quen Darro", "Ilis Moor"]
    album = Album(joined, "Slow Rooms", (Track("Slow One", 1),), folder="wait/a")
    paths, album_id = await held_album(navidrome, tmp_path, album)
    reached, go = anyio.Event(), anyio.Event()

    async def step(name: str) -> None:
        if name == "write verified" and not reached.is_set():
            reached.set()
            await go.wait()

    async with world_for(navidrome, tmp_path, {}) as world:
        world.files.step = step
        recovered = anyio.Event()
        outcome: list[Any] = []

        async def confirm() -> None:
            outcome.append(await world.lists.confirm(album_id, joined))

        async def recover() -> None:
            await world.lists.recover()
            recovered.set()

        async with anyio.create_task_group() as group:
            group.start_soon(confirm)
            await reached.wait()
            group.start_soon(recover)
            await anyio.sleep(1.0)
            waited = not recovered.is_set()
            go.set()
        record = await world.parts.store.fetchone(RECORD, [album_id])
    assert waited
    assert outcome[0].state == "written"
    assert (record["state"], record["source"]) == ("written", OWNER)
    assert raw_tags(paths[0])["albumartists"] == names


async def test_a_song_list_written_after_a_confirmation_keeps_its_receipt(
    navidrome: NavidromeInstance, tmp_path: Path
) -> None:
    """The songs' pass read a file's receipt before an administrator confirmed its album:
    its own write reads it again, so turning the setting off takes both lists back."""
    joined, names = "Pell Austra & Rin Coldwater", ["Pell Austra", "Rin Coldwater"]
    album = Album(joined, "Two Coasts", (Track("Coast One", 1),), folder="receipt/a")
    paths, album_id = await held_album(navidrome, tmp_path, album)
    tags = {p.name: raw_tags(p) for p in paths}
    async with world_for(navidrome, tmp_path, {}) as world:
        sources = world.lists.sources
        resolve = sources.resolve
        confirmed: list[Any] = []

        async def resolving(subject: Any, **kwargs: Any) -> Any:
            if not confirmed:  # (while the songs' pass asks: the administrator confirms)
                confirmed.append(await world.lists.confirm(album_id, joined))
            return await resolve(subject, **kwargs)

        sources.lists[joined] = names  # type: ignore[attr-defined]
        sources.resolve = resolving  # type: ignore[method-assign]
        await world.parts.store.execute("UPDATE artist_lists SET retry_at = 0")
        await world.lists.once()
        row = await world.parts.store.fetchone(
            "SELECT * FROM artist_lists WHERE kind = 'file' AND path LIKE 'receipt/%'"
        )
        both = raw_tags(paths[0])
        world.lists.enabled = False
        await world.lists.once()
    assert confirmed[0].state == "written"
    assert (row["state"], row["album_state"]) == ("written", "written")
    assert json.loads(row["album_artists"]) == names
    assert json.loads(row["previous"]) == {"albumartists": None, "artists": None}
    assert both == {**tags[paths[0].name], "albumartists": names, "artists": names}
    assert raw_tags(paths[0]) == tags[paths[0].name]


@pytest.mark.parametrize("step", ["album releases tagged", "write verified"])
async def test_a_confirmation_a_hard_stop_cut_short_is_finished_after_the_restart(
    navidrome: NavidromeInstance, tmp_path: Path, step: str
) -> None:
    """Killed after its release's tags or a file's write: the decision was recorded
    first, so the next start puts right what the stop left and the next pass finishes the
    album with the confirmed names; turned off, everything is as it was."""
    joined, names = "Vesta Orn & Kip Larrow", ["Vesta Orn", "Kip Larrow"]
    folder = "killed/" + step.replace(" ", "-")
    title = f"Cut Short {step}"
    album = Album(joined, title, (Track("Cut One", 1), Track("Cut Two", 2)), folder=folder)
    paths = write_album(navidrome.music, album)
    tags = {p.name: raw_tags(p) for p in paths}
    navidrome.scan(targets=[folder])
    album_id = album_of(navidrome, folder)
    release = catalog_release(f"cut-{len(step)}", title, joined, 3)
    async with world_for(navidrome, tmp_path, {}) as world:
        owned = await world.parts.engine.owned_album(album_id)
        made = await world.parts.engine.materialize(
            release, owned_album_id=album_id, links=links_for(release, owned.songs)
        )
        [placeholder] = made.created.values()
        await world.lists.once()
        held = await world.parts.store.fetchone(RECORD, [album_id])
    assert (held["state"], held["reason"]) == ("held", "no_list")
    spec = {
        "url": navidrome.base_url,
        "music": str(navidrome.music),
        "database": str(tmp_path / "shijhon.sqlite3"),
        "kill_at": step,
        "action": "artist_confirm",
        "album": album_id,
        "artist": joined,
    }
    with anyio.fail_after(180):
        done = await anyio.run_process(
            [sys.executable, "-m", "tests.harness.killed", json.dumps(spec)], cwd=ROOT, check=False
        )
    assert done.returncode == -signal.SIGKILL, done.stderr.decode()[-3000:]
    async with world_for(navidrome, tmp_path, {}) as world:
        store = world.parts.store
        cut = await store.fetchone(RECORD, [album_id])
        await world.lists.once()
        record = await store.fetchone(RECORD, [album_id])
        shown = album_songs(navidrome, album_id)
        row = await world.parts.engine.placeholder_row(placeholder)
        world.lists.enabled = False
        await world.lists.once()
        undone = await world.parts.engine.placeholder_row(placeholder)
        stored = await store.fetchone(
            "SELECT album_tags FROM releases WHERE ref = ?", [str(release.ref)]
        )
    assert (cut["source"], json.loads(cut["names"])) == (OWNER, names)
    assert (record["state"], record["source"]) == ("written", OWNER)
    assert len(shown) == 3 and all(people(s, "albumartist") == names for s in shown.values())
    assert json.loads(row["tags"])["albumartists"] == names
    assert "albumartists" not in json.loads(undone["tags"])
    assert "albumartists" not in json.loads(stored["album_tags"])
    for path in paths:
        assert raw_tags(path) == tags[path.name], path.name


async def test_a_list_the_album_had_of_its_own_stays_when_turned_off(
    navidrome: NavidromeInstance, tmp_path: Path
) -> None:
    """One of the album's files lists its artists already, and the release filled from
    it took that list: a confirmation lists the other file; turned off, only that file's
    list goes, not the release's nor its song's."""
    joined, names = "Hale Ostin & Mira Quell", ["Hale Ostin", "Mira Quell"]
    title = "Own Words"
    album = Album(joined, title, (Track("Word One", 1), Track("Word Two", 2)), folder="own/a")
    paths = write_album(navidrome.music, album)
    edited(paths[1], albumartists=names)  # (the owner's own list, on the second file)
    tags = {p.name: raw_tags(p) for p in paths}
    navidrome.scan(targets=["own/a"])
    album_id = album_of(navidrome, "own/a")
    release = catalog_release("own-words", title, joined, 3)
    async with world_for(navidrome, tmp_path, {}) as world:
        store = world.parts.store
        owned = await world.parts.engine.owned_album(album_id)
        made = await world.parts.engine.materialize(
            release, owned_album_id=album_id, links=links_for(release, owned.songs)
        )
        [placeholder] = made.created.values()
        before = await world.parts.engine.placeholder_row(placeholder)
        await world.lists.once()
        held = await store.fetchone(RECORD, [album_id])
        done = await world.lists.confirm(album_id, joined)
        world.lists.enabled = False
        await world.lists.once()
        row = await world.parts.engine.placeholder_row(placeholder)
        stored = await store.fetchone(
            "SELECT album_tags FROM releases WHERE ref = ?", [str(release.ref)]
        )
    assert json.loads(before["tags"])["albumartists"] == names  # (copied from the file)
    assert (held["state"], held["reason"]) == ("held", "no_list")
    assert done.state == "written" and done.given == 1
    assert json.loads(row["tags"])["albumartists"] == names
    assert json.loads(stored["album_tags"])["albumartists"] == names
    for path in paths:
        assert raw_tags(path) == tags[path.name], path.name


async def test_disagreeing_sources_are_offered_and_a_file_s_own_other_list_is_not(
    navidrome: NavidromeInstance, tmp_path: Path
) -> None:
    joined = "Sorrel Dane & Ty Wexley"
    plain = Album(joined, "Split Opinions", (Track("Opinion One", 1),), folder="differ/a")
    other = Album(
        joined, "Own Order", (Track("Order One", 1), Track("Order Two", 2)), folder="differ/b"
    )
    write_album(navidrome.music, plain)
    other_paths = write_album(navidrome.music, other)
    edited(other_paths[1], albumartists=["Ty Wexley", "Sorrel Dane", "Ama Fenn"])
    navidrome.scan(targets=["differ/a", "differ/b"])
    plain_id, other_id = album_of(navidrome, "differ/a"), album_of(navidrome, "differ/b")
    async with world_for(navidrome, tmp_path, {}) as world:
        store = world.parts.store
        # (Its release names its two artists: the second file's own list differs.)
        await record_release(
            world.parts, other_id, "Own Order", joined, ("Sorrel Dane", "Ty Wexley")
        )
        await world.lists.once()
        own = await store.fetchone(RECORD, [other_id])
        # Sources that disagree (as two releases with other lists would): offered.
        await store.execute(
            "UPDATE album_artist_lists SET reason = 'lists_differ' WHERE album_id IN (?, ?)",
            [plain_id, other_id],
        )  # (the second as an earlier version recorded it)
        offered = {p.album_id for p in await world.lists.proposals()}
        titles = (
            await world.lists.shown(plain_id, joined, ("Sorrel Dane", "Ty Wexley")),
            await world.lists.shown(other_id, joined, ("Sorrel Dane", "Ty Wexley")),
        )
        refused = await world.lists.confirm(other_id, joined)
    assert own["reason"] == OWN_LIST_DIFFERS
    assert {plain_id, other_id} <= offered
    assert titles == ("Split Opinions", None)  # (the page leaves out the second)
    assert refused.state == "stale"
    assert raw_tags(other_paths[0]).get("albumartists") is None


async def test_a_release_a_fill_gave_the_confirmed_list_is_taken_back_when_off(
    navidrome: NavidromeInstance, tmp_path: Path
) -> None:
    """A release filled from the album's songs after the confirmation took their list, and
    a later pass looked at the album again: that list is Shijhon's (it was never the
    release's own), so turning off takes it out of the release and its placeholder."""
    joined, names = "Wren Halloway & Juno Pike", ["Wren Halloway", "Juno Pike"]
    title = "Late Fill"
    album = Album(joined, title, (Track("Fill One", 1), Track("Fill Two", 2)), folder="fill/a")
    paths, album_id = await held_album(navidrome, tmp_path, album)
    tags = {p.name: raw_tags(p) for p in paths}
    release = catalog_release("late-fill", title, joined, 3)
    async with world_for(navidrome, tmp_path, {}) as world:
        store = world.parts.store
        done = await world.lists.confirm(album_id, joined)
        owned = await world.parts.engine.owned_album(album_id)
        made = await world.parts.engine.materialize(
            release, owned_album_id=album_id, links=links_for(release, owned.songs)
        )
        [placeholder] = made.created.values()
        copied = await world.parts.engine.placeholder_row(placeholder)
        # A song added since: the next pass gives the album's list again.
        added = write_album(navidrome.music, replace(album, tracks=(Track("Fill Four", 4),)))
        navidrome.scan(targets=["fill/a"])
        await store.execute("UPDATE album_artist_lists SET retry_at = 0")
        await world.lists.once()
        record = await store.fetchone(RECORD, [album_id])
        world.lists.enabled = False
        await world.lists.once()
        row = await world.parts.engine.placeholder_row(placeholder)
        stored = await store.fetchone(
            "SELECT album_tags FROM releases WHERE ref = ?", [str(release.ref)]
        )
    assert done.state == "written"
    assert json.loads(copied["tags"])["albumartists"] == names  # (the fill's copy)
    assert json.loads(record["found"]) == {}  # (noted at the first write only)
    assert "albumartists" not in json.loads(stored["album_tags"])
    assert "albumartists" not in json.loads(row["tags"])
    for path in paths:
        assert raw_tags(path) == tags[path.name], path.name
    assert raw_tags(added[0]).get("albumartists") is None


async def test_turned_off_after_the_upgrade_an_album_s_older_record_takes_no_list_back(
    navidrome: NavidromeInstance, tmp_path: Path
) -> None:
    """An album recorded before releases' own lists were noted (no ``found``), with no
    receipt of a list Shijhon gave: its release and placeholder keep the list they have."""
    joined, names = "Odile Marsh & Kit Varga", ["Odile Marsh", "Kit Varga"]
    title = "Before Notes"
    album = Album(joined, title, (Track("Note One", 1), Track("Note Two", 2)), folder="old/a")
    write_album(navidrome.music, album)
    navidrome.scan(targets=["old/a"])
    album_id = album_of(navidrome, "old/a")
    release = catalog_release("before-notes", title, joined, 3)
    async with world_for(navidrome, tmp_path, {}) as world:
        store = world.parts.store
        owned = await world.parts.engine.owned_album(album_id)
        made = await world.parts.engine.materialize(
            release, owned_album_id=album_id, links=links_for(release, owned.songs)
        )
        [placeholder] = made.created.values()
        # Lists Shijhon has no receipt for (as the owner's own lists, or another tool's).
        await world.parts.engine.list_album_artists(str(release.ref), names, owned=True)
        await world.parts.engine.list_album_artists_of(placeholder, names)
        # The album's record as a version before migration 0049 left it.
        await store.execute(
            "INSERT INTO album_artist_lists (album_id, artist, state, reason, source, names,"
            " evidence, updated_at, retry_at) VALUES (?, ?, 'written', '', ?, ?, '[]', 0, NULL)",
            [album_id, joined, OWNER, json.dumps(names)],
        )
        world.lists.enabled = False
        await world.lists.once()
        row = await world.parts.engine.placeholder_row(placeholder)
        stored = await store.fetchone(
            "SELECT album_tags FROM releases WHERE ref = ?", [str(release.ref)]
        )
    assert json.loads(stored["album_tags"])["albumartists"] == names
    assert json.loads(row["tags"])["albumartists"] == names


async def test_a_confirmation_for_an_album_every_song_lists_by_now_records_nothing(
    navidrome: NavidromeInstance, tmp_path: Path
) -> None:
    """While the confirmation waited, every song got the list another way (the page would
    no longer offer the album): "stale", and no decision of the owner's recorded."""
    joined, names = "Lark Benton & Isa Roe", ["Lark Benton", "Isa Roe"]
    album = Album(joined, "Meanwhile", (Track("While One", 1), Track("While Two", 2)),
                  folder="meanwhile/a")  # fmt: skip
    paths, album_id = await held_album(navidrome, tmp_path, album)
    for path in paths:
        edited(path, albumartists=names)
    navidrome.scan(targets=["meanwhile/a"])
    tags = {p.name: raw_tags(p) for p in paths}
    async with world_for(navidrome, tmp_path, {}) as world:
        store = world.parts.store
        done = await world.lists.confirm(album_id, joined)
        record = await store.fetchone(RECORD, [album_id])
    assert done.state == "stale"
    assert (record["state"], record["source"]) == ("held", "")
    for path in paths:
        assert raw_tags(path) == tags[path.name], path.name

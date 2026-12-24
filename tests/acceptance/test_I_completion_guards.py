"""Suite I (continued) - the guards around completing an album, against a real Navidrome:
what no path may write, whoever asks.

- Two songs added to an album never take one disc and track number, whether the matcher,
  an administrator's edition change or an app's use of an exact release chose the release;
  the engine refuses it itself (sharing a place with an owned song stays allowed where the
  release's numbering is kept).
- An album an administrator chose not to complete is never completed by an exact catalog
  action, also when its files say it is complete by now; an album with an edition of its
  own (a saved plan) takes only that edition - and does take it, whatever its files'
  totals say.
- An old ID of a fill the cleanup took out adds back only that release, while it is the
  album's plan; an administrator's decision on the album retires such records, and with
  completing albums off an album left with its own songs gets nothing back. A record is
  kept and added back only while its songs and places agree with the album's plan.
- An album found complete is matched again once its files change; a completed album whose
  own files changed needs a look, its added songs staying as they are - also when a song
  of its own goes while the catalog is asked for its track list.
- The plan the cleanup leaves an album with is the track list its record of the removal
  keeps, also when a reading added a track between the two; Change edition retires every
  song its removal takes out, also one a reading added after it read the old songs.
- The upgrade to schema 47 converts representative state once, and plans, written songs and
  replacements an earlier version left unfinished work after it.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from shijhon.catalog.base import SearchResults
from shijhon.catalog.model import CatalogRelease, CatalogTrack
from shijhon.cleanup import OldIds
from shijhon.dashboard import library
from shijhon.fill.fills import FILES_CHANGED, NOT_COMPLETED, ChoiceRefused, Decision, Fills
from shijhon.fill.refresh import Refresh
from shijhon.fill.repair import inspect_album
from shijhon.fill.track_lists import TrackLists
from shijhon.matching.matcher import Matcher, clashes, complete_by_tags, confirm
from shijhon.placeholders.engine import MaterializeError, Removal, Statements
from shijhon.store.db import latest_schema
from tests.harness.engine import (
    EDITIONS_ARTIST,
    Editions,
    EngineParts,
    cleanup_for,
    edition,
    engine_for,
    fills_for,
    track_lists_for,
)
from tests.harness.library import Album, Track, write_album
from tests.harness.navidrome import NavidromeInstance
from tests.unit.upgrades import before_0052, before_0053


@pytest.fixture(scope="module")
def state(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("completion-guards")


def owned_album(
    nd: NavidromeInstance, title: str, numbers: tuple[int, ...] = (1,), *, total: int | None = None
) -> str:
    """An owned album with the songs ``numbers`` of the editions of ``title`` (``total``:
    their files' track total, with a disc total of one: then they can say they are all)."""
    tracks = tuple(Track(f"{title} Song {n}", n, seconds=3) for n in numbers)
    write_album(
        nd.music,
        Album(EDITIONS_ARTIST, title, tracks, track_total=total, disc_total=1 if total else None),
    )
    nd.scan(full=True)
    albums = nd.client().ok("getAlbumList2", {"type": "alphabeticalByName", "size": 500})
    return next(str(a["id"]) for a in albums["albumList2"]["album"] if a["name"] == title)


class Searchable(Editions):
    """``Editions`` that a match can search: every release is found, and its songs."""

    async def search(self, term: str, limit: int = 20) -> SearchResults:
        albums = tuple(replace(r, tracks=()) for r in self.releases.values())
        songs = tuple(t for r in self.releases.values() for t in r.tracks)
        return SearchResults(albums=albums, songs=songs)

    async def songs_by_isrc(self, isrc: str) -> tuple[CatalogTrack, ...]:
        return tuple(t for r in self.releases.values() for t in r.tracks if t.isrc == isrc)


def owned_album_id(nd: NavidromeInstance, title: str) -> str:
    albums = nd.client().ok("getAlbumList2", {"type": "alphabeticalByName", "size": 500})
    return next(str(a["id"]) for a in albums["albumList2"]["album"] if a["name"] == title)


def doubling(key: str, title: str) -> CatalogRelease:
    """An edition of ``title`` with four tracks whose tracks 3 and 4 are both track 3."""
    base = edition(key, 4, title)
    return replace(
        base, tracks=tuple(replace(t, number=3) if t.number == 4 else t for t in base.tracks)
    )


async def numbers(parts: EngineParts, ident: str) -> list[int]:
    found = await parts.navidrome.songs_of_album(ident)
    return sorted(int(s["trackNumber"]) for s in found if not s.get("missing"))


async def match(parts: EngineParts, ident: str) -> Any:
    row = await parts.store.fetchone(
        "SELECT outcome, release_ref, reason, plan FROM album_matches WHERE album_id = ?", [ident]
    )
    return dict(row) if row is not None else None


async def shown_with(fills: Fills, ident: str, release: CatalogRelease) -> None:
    """The album shown complete with ``release``, as a match leaves it."""
    owned = await fills._owned(ident)
    assert owned is not None
    links = confirm(owned, release)
    assert links is not None
    ref = str(release.ref)
    decision = Decision("deferred", "", release, links, [ref], ref)
    decision.shares = clashes(owned, release, links)
    await fills._record(ident, decision, owned)


async def written(parts: EngineParts) -> int:
    row = await parts.store.fetchone("SELECT COUNT(*) AS n FROM placeholders")
    return int(row["n"]) if row is not None else 0


@pytest.mark.anyio
async def test_two_added_songs_never_take_one_place_whoever_chose_the_release(
    navidrome: NavidromeInstance, state: Path
) -> None:
    title = "I Guards Doubled"
    ident = owned_album(navidrome, title)
    doubled = doubling("i-dbl-a", title)
    fitting = edition("i-dbl-b", 4, title)
    async with engine_for(navidrome, state) as parts:
        before = await written(parts)
        # The engine itself refuses, also where the release's numbering is kept.
        owned = await parts.engine.owned_album(ident)
        links = {doubled.tracks[0].ref: str(owned.songs[0]["id"])}
        with pytest.raises(MaterializeError, match="another song's place"):
            await parts.engine.materialize(doubled, owned_album_id=ident, links=links)
        async with parts.engine.lock_for(str(doubled.ref)):
            with pytest.raises(MaterializeError, match="another song's place"):
                await parts.engine.materialize_held(
                    doubled, owned_album_id=ident, links=links, share_positions=True
                )
        assert await numbers(parts, ident) == [1] and await written(parts) == before
        fills = fills_for(parts.engine, parts.store, parts.navidrome, doubled, fitting)
        # An app's use of the exact release: refused before anything is written.
        with pytest.raises(ChoiceRefused, match="two tracks to add at one disc and track"):
            await fills.first_use(doubled, "a test")
        # An administrator's edition change to it: refused too.
        await shown_with(fills, ident, fitting)
        shown = await match(parts, ident)
        with pytest.raises(ChoiceRefused, match="two tracks to add at one disc and track"):
            await fills.change_edition(ident, str(doubled.ref), None)
        assert await match(parts, ident) == shown
        # A plan saved with such a release before is no plan: the album is matched again.
        await shown_with(fills, ident, doubled)
        owned_now = await fills._owned(ident)
        assert owned_now is not None and await fills._planned(ident, owned_now) is None
        assert await numbers(parts, ident) == [1] and await written(parts) == before


@pytest.mark.anyio
async def test_an_album_left_with_its_own_songs_takes_no_exact_release_whatever_its_files_say(
    navidrome: NavidromeInstance, state: Path
) -> None:
    """Don't complete stands, also once the album's files say every track is there (an
    exact catalog ID of a bigger edition of its very name would otherwise add its other
    songs, as it does for an album complete by its files)."""
    title = "I Guards Kept"
    ident = owned_album(navidrome, title, (1, 2), total=2)
    bigger = edition("i-kept-big", 4, title)
    async with engine_for(navidrome, state) as parts:
        before = await written(parts)
        fills = fills_for(parts.engine, parts.store, parts.navidrome, bigger)
        owned = await fills._owned(ident)
        assert owned is not None and complete_by_tags(owned)  # (its files say so)
        await fills._record(ident, Decision("kept", NOT_COMPLETED, None, {}, [], None), owned)
        kept = await match(parts, ident)
        with pytest.raises(ChoiceRefused, match="settled match or owner decision"):
            await fills.first_use(bigger, "a star")
        assert await match(parts, ident) == kept
        assert await numbers(parts, ident) == [1, 2] and await written(parts) == before
        # Without the decision, the bigger edition's other songs join it on their first use.
        await parts.store.execute("DELETE FROM album_matches WHERE album_id = ?", [ident])
        assert await fills.first_use(bigger, "a star") == ident
        assert await numbers(parts, ident) == [1, 2, 3, 4]


@pytest.mark.anyio
async def test_an_album_with_an_edition_of_its_own_takes_only_that_edition(
    navidrome: NavidromeInstance, state: Path
) -> None:
    """An album shown complete with a release keeps that edition when its files start
    saying it is complete: an exact catalog ID of a bigger edition of its name adds
    nothing (the plan is matched again first)."""
    title = "I Guards Planned"
    ident = owned_album(navidrome, title)
    planned, bigger = edition("i-plan-a", 3, title), edition("i-plan-b", 5, title)
    async with engine_for(navidrome, state) as parts:
        before = await written(parts)
        fills = fills_for(parts.engine, parts.store, parts.navidrome, planned, bigger)
        await shown_with(fills, ident, planned)
        owned_album(navidrome, title, total=1)  # retagged: one track of one
        retagged = await fills._owned(ident)
        assert retagged is not None and complete_by_tags(retagged)
        with pytest.raises(ChoiceRefused):
            await fills.first_use(bigger, "a playlist entry")
        found = await match(parts, ident)
        assert (found["outcome"], found["release_ref"]) == ("deferred", str(planned.ref))
        assert await numbers(parts, ident) == [1] and await written(parts) == before


@pytest.mark.anyio
async def test_a_valid_plan_s_own_release_completes_the_album_whatever_its_files_totals_say(
    navidrome: NavidromeInstance, state: Path
) -> None:
    """The album was completed from A, its own file retagged one track of one, and its
    unused added songs taken out by the cleanup: its plan (A, from the cleanup's record)
    still fits. A catalog ID of A completes it as its use would - its songs back under
    their old IDs -; one of another edition adds nothing."""
    title = "I Guards Plan Totals"
    ident = owned_album(navidrome, title)
    planned, other = edition("i-ptot-a", 3, title), edition("i-ptot-b", 4, title)
    async with engine_for(navidrome, state) as parts:
        await parts.engine.load_removed()
        fills = fills_for(parts.engine, parts.store, parts.navidrome, planned, other)
        await shown_with(fills, ident, planned)
        filled = await fills.fill_album(ident, "a test")
        assert filled is not None and filled.outcome == "filled"
        owned_album(navidrome, title, total=1)  # retagged: one track of one
        songs = await taken_out_by_the_cleanup(parts, fills, ident, planned)
        retagged = await fills._owned(ident)
        assert retagged is not None and complete_by_tags(retagged)
        assert await fills._planned(ident, retagged) is not None
        before = await written(parts)
        with pytest.raises(ChoiceRefused, match="differs from the owned album plan"):
            await fills.first_use(other, "a star")
        assert await numbers(parts, ident) == [1] and await written(parts) == before
        assert await fills.first_use(planned, "a star") == ident
        assert await numbers(parts, ident) == [1, 2, 3]
        rows = await parts.store.fetchall(
            "SELECT song_id FROM placeholders WHERE release_ref = ? ORDER BY track",
            [str(planned.ref)],
        )
        assert [str(r["song_id"]) for r in rows] == songs


async def taken_out_by_the_cleanup(
    parts: EngineParts, fills: Fills, ident: str, release: CatalogRelease
) -> list[str]:
    """The album filled from ``release`` on a use (unless it is), then taken out by the
    cleanup as unused (its record kept, the album shown complete with it again): the old
    song IDs."""
    if not await fills._filled(ident):
        await shown_with(fills, ident, release)
        decision = await fills.fill_album(ident, "a test")
        assert decision is not None and decision.outcome == "filled", decision
    rows = await parts.store.fetchall(
        "SELECT song_id FROM placeholders WHERE release_ref = ? ORDER BY track",
        [str(release.ref)],
    )
    songs = [str(r["song_id"]) for r in rows]
    also = await fills.taken_out(ident, str(release.ref))
    assert also is not None
    removal = await parts.engine.remove_release(str(release.ref), also=also)
    assert removal.removed == len(songs)
    assert await parts.engine.removed_record(str(release.ref)) is not None
    return songs


@pytest.mark.anyio
async def test_old_ids_add_back_only_the_album_s_unchanged_plan(
    navidrome: NavidromeInstance, state: Path
) -> None:
    """An old ID of a fill the cleanup took out adds it back - with the same song IDs -
    while that release is the album's plan; once the plan is another edition, it adds
    nothing (never the other edition), and an administrator's choice of another edition
    retires the record."""
    title = "I Guards Old IDs"
    ident = owned_album(navidrome, title)
    first, second = edition("i-old-a", 3, title), edition("i-old-b", 4, title)
    async with engine_for(navidrome, state) as parts:
        await parts.engine.load_removed()
        fills = fills_for(parts.engine, parts.store, parts.navidrome, first, second)
        old_ids = OldIds(parts.engine, fills=fills)
        songs = await taken_out_by_the_cleanup(parts, fills, ident, first)
        # Unchanged: added back as it was.
        await old_ids._add_back(str(first.ref), "star")
        assert await numbers(parts, ident) == [1, 2, 3]
        again = await parts.store.fetchall(
            "SELECT song_id FROM placeholders WHERE release_ref = ? ORDER BY track",
            [str(first.ref)],
        )
        assert [str(r["song_id"]) for r in again] == songs
        # Taken out again; the album's plan is another edition by now (matched again).
        await taken_out_by_the_cleanup(parts, fills, ident, first)
        await shown_with(fills, ident, second)
        await old_ids._add_back(str(first.ref), "star")
        assert await numbers(parts, ident) == [1]
        assert await parts.engine.removed_record(str(first.ref)) is not None
        # An administrator's choice of the other edition retires the old record: its IDs
        # add nothing back, and a use of one is not found.
        await shown_with(fills, ident, first)
        decision = await fills.change_edition(ident, str(second.ref), None)
        assert (decision.outcome, decision.release_ref) == ("deferred", str(second.ref))
        assert await parts.engine.removed_record(str(first.ref)) is None
        assert parts.engine.removed_release(songs[0]) is None
        retired = await parts.store.fetchall(
            "SELECT song_id FROM replaced_songs WHERE album_id = ?", [ident]
        )
        assert {str(r["song_id"]) for r in retired} == set(songs)
        assert await numbers(parts, ident) == [1]


@pytest.mark.anyio
async def test_dont_complete_retires_the_cleanup_s_record_also_with_completion_off(
    navidrome: NavidromeInstance, state: Path
) -> None:
    """Don't complete on an album whose fill the cleanup took out retires its record; and
    with completing albums off (no fills), an old ID of an album left with its own songs
    adds nothing back, while another album's old ID still adds its fill back as it was."""
    title, other = "I Guards Left", "I Guards Restored"
    ident, restored = owned_album(navidrome, title), owned_album(navidrome, other)
    left, back = edition("i-left-a", 3, title), edition("i-left-b", 3, other)
    async with engine_for(navidrome, state) as parts:
        await parts.engine.load_removed()
        fills = fills_for(parts.engine, parts.store, parts.navidrome, left, back)
        songs = await taken_out_by_the_cleanup(parts, fills, ident, left)
        decision = await fills.dont_complete(ident, None)
        assert decision.outcome == "kept"
        assert await parts.engine.removed_record(str(left.ref)) is None
        assert parts.engine.removed_release(songs[0]) is None
        # A record kept from before such a choice (written as earlier versions left it):
        # with completing albums off, its old IDs add nothing back to the album.
        songs = await taken_out_by_the_cleanup(parts, fills, ident, left)
        owned = await fills._owned(ident)
        await fills._record(ident, Decision("kept", NOT_COMPLETED, None, {}, [], None), owned)
        off = OldIds(parts.engine, fills=None)
        await off._add_back(str(left.ref), "star")
        assert await numbers(parts, ident) == [1]
        assert await parts.engine.removed_record(str(left.ref)) is not None
        # Another album's fill, taken out by the cleanup: its old ID adds it back as it was.
        back_songs = await taken_out_by_the_cleanup(parts, fills, restored, back)
        await off._add_back(str(back.ref), "star")
        assert await numbers(parts, restored) == [1, 2, 3]
        rows = await parts.store.fetchall(
            "SELECT song_id FROM placeholders WHERE release_ref = ? ORDER BY track",
            [str(back.ref)],
        )
        assert [str(r["song_id"]) for r in rows] == back_songs


@pytest.mark.anyio
async def test_an_album_found_complete_is_matched_again_when_its_files_change(
    navidrome: NavidromeInstance, state: Path
) -> None:
    """An album complete by its files' track totals is matched again once it has another
    number of songs (the background check's list says so, no request), and - looked at a
    week later - once its songs changed with the same number; until then, never."""
    title = "I Guards Complete"
    paths = write_album(
        navidrome.music,
        Album(
            EDITIONS_ARTIST,
            title,
            tuple(Track(f"{title} Song {n}", n, seconds=3) for n in (1, 2, 3)),
            track_total=3,
        ),
    )
    navidrome.scan(full=True)
    ident = owned_album_id(navidrome, title)
    release = edition("i-complete-a", 3, title)
    async with engine_for(navidrome, state) as parts:
        fills = fills_for(parts.engine, parts.store, parts.navidrome, release)
        fills.matcher = Matcher(Searchable(release))  # type: ignore[arg-type]
        found = await fills.fill(ident, background=True)
        assert found is not None and found.outcome == "complete"
        assert not await fills.due(ident, songs=3)
        paths[2].unlink()  # a song of it removed: two of three now
        navidrome.scan(full=True)
        assert await fills.due(ident, songs=2)
        again = await fills.fill(ident, background=True)
        assert again is not None and again.outcome == "deferred"
        assert (await match(parts, ident))["release_ref"] == str(release.ref)
        # Whole again (its third song back, matched anew): found complete once more.
        write_album(
            navidrome.music,
            Album(
                EDITIONS_ARTIST,
                title,
                tuple(Track(f"{title} Song {n}", n, seconds=3) for n in (1, 2, 3)),
                track_total=3,
            ),
        )
        navidrome.scan(full=True)
        await parts.store.execute("DELETE FROM album_matches WHERE album_id = ?", [ident])
        whole = await fills.fill(ident, background=True)
        assert whole is not None and whole.outcome == "complete"
        # Retagged with the same number of songs: looked at again a week later.
        write_album(  # the totals taken off: the same three songs, now partial by their tags
            navidrome.music,
            Album(
                EDITIONS_ARTIST,
                title,
                tuple(Track(f"{title} Song {n}", n, seconds=3) for n in (1, 2, 3)),
            ),
        )
        navidrome.scan(full=True)
        assert not await fills.due(ident, songs=3)  # (a week has not gone by)
        fills.clock = lambda: time.time() + 8 * 86400
        assert not await fills.due(ident, songs=3)  # (no reads left in this run)
        fills.complete_reads = 1  # (what a run of the background check allows)
        assert await fills.due(ident, songs=3) and fills.complete_reads == 0


@pytest.mark.anyio
async def test_a_completed_album_whose_files_changed_needs_a_look_and_keeps_its_songs(
    navidrome: NavidromeInstance, state: Path
) -> None:
    """A song of its own that the added songs were matched with is gone: the track list's
    reading writes nothing for it and lists it under Needs a look - its added songs stay,
    with their IDs. With the file back, Check again lists it as completed again."""
    title = "I Guards Files"
    paths = write_album(
        navidrome.music,
        Album(
            EDITIONS_ARTIST, title, tuple(Track(f"{title} Song {n}", n, seconds=3) for n in (1, 2))
        ),
    )
    navidrome.scan(full=True)
    ident = owned_album_id(navidrome, title)
    release = edition("i-files-a", 4, title)
    async with engine_for(navidrome, state) as parts:
        fills = fills_for(parts.engine, parts.store, parts.navidrome, release)
        await shown_with(fills, ident, release)
        filled = await fills.fill_album(ident, "a test")
        assert filled is not None and filled.outcome == "filled"
        added = await parts.store.fetchall(
            "SELECT song_id FROM placeholders WHERE release_ref = ? ORDER BY track",
            [str(release.ref)],
        )
        songs = [str(r["song_id"]) for r in added]
        paths[1].unlink()
        navidrome.scan(full=True)
        later = replace(
            release, tracks=(*release.tracks, *edition("i-files-b", 5, title).tracks[4:])
        )
        lists = TrackLists(
            parts.store, Refresh(parts.store, parts.navidrome, parts.engine, Editions(later)), fills
        )
        lists.clock = lambda: time.time() + 40 * 86400
        counts = await lists.run(run_seconds=6 * 3600)
        assert counts is not None and counts.get("refused") == 1 and not counts.get("added")
        found = await match(parts, ident)
        assert (found["outcome"], found["reason"]) == ("review", FILES_CHANGED)
        assert await numbers(parts, ident) == [1, 3, 4]  # the added songs as they were
        again = await parts.store.fetchall(
            "SELECT song_id FROM placeholders WHERE release_ref = ? ORDER BY track",
            [str(release.ref)],
        )
        assert [str(r["song_id"]) for r in again] == songs
        looked = await library.counts(parts.store, fills.scope, None)
        assert looked.look >= 1
        listed = await parts.store.fetchall(
            f"SELECT album_id FROM album_matches WHERE {library.LISTS['look']}"  # noqa: S608
        )
        assert ident in {str(r["album_id"]) for r in listed}
        listed = await parts.store.fetchall(
            f"SELECT album_id FROM album_matches WHERE {library.LISTS['completed']}"  # noqa: S608
        )
        assert ident not in {str(r["album_id"]) for r in listed}
        # The file back: Check again lists it as completed again.
        write_album(
            navidrome.music,
            Album(
                EDITIONS_ARTIST,
                title,
                tuple(Track(f"{title} Song {n}", n, seconds=3) for n in (1, 2)),
            ),
        )
        navidrome.scan(full=True)
        checked = await fills.check_again(ident)
        assert checked is not None and checked.outcome == "filled"
        assert (await match(parts, ident))["outcome"] == "filled"
        assert await numbers(parts, ident) == [1, 2, 3, 4]


@pytest.mark.anyio
async def test_a_song_of_its_own_gone_while_the_catalog_answers_stops_the_reading(
    navidrome: NavidromeInstance, state: Path
) -> None:
    """The album's own files fit its added songs when the track list's reading begins; a
    song of its own they were matched with goes while the catalog is asked (removed, the
    library scanned). Looked at again under the release's lock, nothing is written - not
    the track the catalog added - and the album needs a look, its added songs staying."""
    title = "I Guards Files Late"
    paths = write_album(
        navidrome.music,
        Album(
            EDITIONS_ARTIST, title, tuple(Track(f"{title} Song {n}", n, seconds=3) for n in (1, 2))
        ),
    )
    navidrome.scan(full=True)
    ident = owned_album_id(navidrome, title)
    release = edition("i-late-a", 4, title)
    later = replace(release, tracks=(*release.tracks, *edition("i-late-b", 5, title).tracks[4:]))

    class Removing(Editions):
        """A catalog during whose answer the album's second song of its own goes."""

        async def album(self, ident: str) -> CatalogRelease:
            paths[1].unlink()
            navidrome.scan(full=True)
            return await super().album(ident)

    async with engine_for(navidrome, state) as parts:
        fills = fills_for(parts.engine, parts.store, parts.navidrome, release)
        await shown_with(fills, ident, release)
        filled = await fills.fill_album(ident, "a test")
        assert filled is not None and filled.outcome == "filled"
        songs = await placed(parts, release)
        lists = TrackLists(
            parts.store, Refresh(parts.store, parts.navidrome, parts.engine, Removing(later)), fills
        )
        lists.clock = lambda: time.time() + 40 * 86400
        counts = await lists.run(run_seconds=6 * 3600)
        assert counts is not None and counts.get("refused") == 1 and not counts.get("added")
        found = await match(parts, ident)
        assert (found["outcome"], found["reason"]) == ("review", FILES_CHANGED)
        assert await numbers(parts, ident) == [1, 3, 4]
        assert await placed(parts, release) == songs


@pytest.mark.anyio
async def test_the_cleanup_s_plan_is_the_track_list_its_record_keeps(
    navidrome: NavidromeInstance, state: Path
) -> None:
    """The cleanup asked for the album's plan, then a track list's reading added a track
    before the removal took the release's lock: the plan the album is shown complete with
    is the release as the removal recorded it - with that track -, and its next use adds
    every song back under its old ID."""
    title = "I Guards Snapshot"
    ident = owned_album(navidrome, title)
    release = edition("i-snap-a", 3, title)
    more = edition("i-snap-b", 4, title).tracks[3]
    later = replace(release, tracks=(*release.tracks, replace(more, album=release.ref)))
    async with engine_for(navidrome, state) as parts:
        await parts.engine.load_removed()
        fills = fills_for(parts.engine, parts.store, parts.navidrome, release)
        await shown_with(fills, ident, release)
        filled = await fills.fill_album(ident, "a test")
        assert filled is not None and filled.outcome == "filled"
        also = await fills.taken_out(ident, str(release.ref))  # the cleanup's plan asked for
        assert also is not None
        lists = await track_lists_for(parts.engine, parts.store, parts.navidrome, later)
        counts = await lists.run(run_seconds=6 * 3600)
        assert counts is not None and counts.get("added") == 1  # before the removal's lock
        rows = await parts.store.fetchall(
            "SELECT song_id, track_ref FROM placeholders WHERE release_ref = ?",
            [str(release.ref)],
        )
        songs = {str(r["track_ref"]): str(r["song_id"]) for r in rows}
        assert len(songs) == 3
        removal = await parts.engine.remove_release(str(release.ref), also=also)
        assert removal.removed == 3
        found = await match(parts, ident)
        plan = json.loads(found["plan"])
        planned = {f"{t['ref']['catalog']}:{t['ref']['id']}" for t in plan["release"]["tracks"]}
        assert set(songs) <= planned and str(more.ref.id) in {t.rsplit(":", 1)[1] for t in planned}
        assert found["outcome"] == "deferred" and len(planned) == 4
        # Its next use: every song back, under its old ID.
        used = await fills.fill_album(ident, "a use")
        assert used is not None and used.outcome == "filled"
        back = await parts.store.fetchall(
            "SELECT song_id, track_ref FROM placeholders WHERE release_ref = ?",
            [str(release.ref)],
        )
        assert {str(r["track_ref"]): str(r["song_id"]) for r in back} == songs
        assert await numbers(parts, ident) == [1, 2, 3, 4]


@pytest.mark.anyio
async def test_change_edition_retires_every_song_its_removal_takes_out(
    navidrome: NavidromeInstance, state: Path
) -> None:
    """A track list's reading added a song to the old release after Change edition read the
    old songs and before its removal took the release's lock: that song is retired with the
    others - a use of any of them waits while the removal is under way, and is not found
    once it is done."""
    title = "I Guards Edition Race"
    ident = owned_album(navidrome, title)
    old, new = edition("i-erace-a", 3, title), edition("i-erace-b", 4, title)
    more = edition("i-erace-c", 4, title).tracks[3]
    later = replace(old, tracks=(*old.tracks, replace(more, album=old.ref)))
    async with engine_for(navidrome, state) as parts:
        await parts.engine.load_removed()
        fills = fills_for(parts.engine, parts.store, parts.navidrome, old, new)
        await shown_with(fills, ident, old)
        filled = await fills.fill_album(ident, "a test")
        assert filled is not None and filled.outcome == "filled"
        cleanup = cleanup_for(parts.engine, navidrome, state, fills)
        lists = await track_lists_for(parts.engine, parts.store, parts.navidrome, later)
        songs: list[str] = []
        states: dict[str, str] = {}

        async def step(name: str) -> None:
            if name == "taken out":  # (its files gone, its transaction to come)
                for song in songs:
                    states[song] = await fills.replacements._state(song)

        async def take_out(ref: str, also: Statements) -> Removal:
            # (Change edition has read the old songs: a reading adds one before the lock.)
            counts = await lists.run(run_seconds=6 * 3600)
            assert counts is not None and counts.get("added") == 1
            rows = await parts.store.fetchall(
                "SELECT song_id FROM placeholders WHERE release_ref = ?", [ref]
            )
            songs.extend(str(r["song_id"]) for r in rows)
            parts.engine.step = step
            try:
                return await cleanup.take_out_now(ref, also)
            finally:
                parts.engine.step = None

        decision = await fills.change_edition(ident, str(new.ref), take_out)
        assert (decision.outcome, decision.removed) == ("deferred", 3)
        assert len(songs) == 3 and states == dict.fromkeys(songs, "wait")
        retired = await parts.store.fetchall(
            "SELECT song_id FROM replaced_songs WHERE album_id = ?", [ident]
        )
        assert {str(r["song_id"]) for r in retired} == set(songs)
        for song in songs:
            assert await fills.replacements._state(song) == "gone"
        assert await numbers(parts, ident) == [1]


async def placed(parts: EngineParts, release: CatalogRelease) -> dict[str, str]:
    """The release's added songs: track -> song ID."""
    rows = await parts.store.fetchall(
        "SELECT track_ref, song_id FROM placeholders WHERE release_ref = ?", [str(release.ref)]
    )
    return {str(r["track_ref"]): str(r["song_id"]) for r in rows}


@pytest.mark.anyio
async def test_a_record_that_agrees_with_the_chosen_edition_brings_its_songs_back_as_they_were(
    navidrome: NavidromeInstance, state: Path
) -> None:
    """Edition B's songs - also one a song's commit added from a later listing - taken out
    by the cleanup come back under their old IDs on the album's next use; and once the
    album was completed from A after a match, an administrator changes it back to B, whose
    track list is as the record keeps it: the record stays, and the album's next use adds
    B's songs back under their old IDs."""
    title = "I Guards Record Kept"
    ident = owned_album(navidrome, title)
    first = edition("i-rkept-b", 3, title)
    whole = edition("i-rkept-b", 4, title)  # (its later listing: one track more)
    other = edition("i-rkept-a", 3, title)
    async with engine_for(navidrome, state) as parts:
        await parts.engine.load_removed()
        fills = fills_for(parts.engine, parts.store, parts.navidrome, whole, other)
        await shown_with(fills, ident, first)
        filled = await fills.fill_album(ident, "a test")
        assert filled is not None and filled.outcome == "filled"
        owned = await parts.engine.owned_album(ident)
        links = {whole.tracks[0].ref: str(owned.songs[0]["id"])}
        await parts.engine.materialize(  # a song's commit, from the later listing
            whole, owned_album_id=ident, links=links, only=[whole.tracks[3].ref]
        )
        songs = await placed(parts, whole)
        assert len(songs) == 3
        await taken_out_by_the_cleanup(parts, fills, ident, whole)
        # Its next use, by the plan the cleanup left: every song back as it was.
        back = await fills.fill_album(ident, "a use")
        assert back is not None and back.outcome == "filled"
        assert await placed(parts, whole) == songs
        await taken_out_by_the_cleanup(parts, fills, ident, whole)
        await shown_with(fills, ident, other)
        used = await fills.fill_album(ident, "a test")
        assert used is not None and used.outcome == "filled"
        cleanup = cleanup_for(parts.engine, navidrome, state, fills)
        decision = await fills.change_edition(ident, str(whole.ref), cleanup.take_out_now)
        assert (decision.outcome, decision.release_ref) == ("deferred", str(whole.ref))
        assert await parts.engine.removed_record(str(whole.ref)) is not None
        back = await fills.fill_album(ident, "a use")
        assert back is not None and back.outcome == "filled"
        assert await placed(parts, whole) == songs
        assert await numbers(parts, ident) == [1, 2, 3, 4]


@pytest.mark.anyio
async def test_a_record_of_the_same_release_with_another_track_list_brings_nothing_back(
    navidrome: NavidromeInstance, state: Path
) -> None:
    """Edition B's four songs were taken out by the cleanup; by now the catalog lists B
    with three tracks. Neither an administrator's change to B (from A, filled after a
    match) nor a match that saves B's current list as the album's plan lets B's record
    add its fourth song back: the album's next use adds B as the plan has it."""
    title, again = "I Guards Record Stale", "I Guards Record Replanned"
    ident, replanned = owned_album(navidrome, title), owned_album(navidrome, again)
    old = edition("i-rstale-b", 4, title)
    current = replace(old, tracks=old.tracks[:3])  # (B as the catalog lists it now)
    other = edition("i-rstale-a", 3, title)
    old_again = edition("i-rstale-c", 4, again)
    current_again = replace(old_again, tracks=old_again.tracks[:3])
    async with engine_for(navidrome, state) as parts:
        await parts.engine.load_removed()
        before = fills_for(parts.engine, parts.store, parts.navidrome, old, other, old_again)
        stale = await taken_out_by_the_cleanup(parts, before, ident, old)
        await shown_with(before, ident, other)
        used = await before.fill_album(ident, "a test")
        assert used is not None and used.outcome == "filled"
        # Change edition to B as listed now: B's record goes, its IDs retired.
        fills = fills_for(parts.engine, parts.store, parts.navidrome, current, other)
        cleanup = cleanup_for(parts.engine, navidrome, state, fills)
        decision = await fills.change_edition(ident, str(current.ref), cleanup.take_out_now)
        assert (decision.outcome, decision.release_ref) == ("deferred", str(current.ref))
        assert await parts.engine.removed_record(str(old.ref)) is None
        retired = await parts.store.fetchall(
            "SELECT song_id FROM replaced_songs WHERE album_id = ?", [ident]
        )
        assert stale[2] in {str(r["song_id"]) for r in retired}  # (its fourth song's ID)
        back = await fills.fill_album(ident, "a use")
        assert back is not None and back.outcome == "filled"
        assert await numbers(parts, ident) == [1, 2, 3]
        assert stale[2] not in (await placed(parts, current)).values()
        # A plan of B's current list saved by a match: its use adds B as listed now.
        taken = await taken_out_by_the_cleanup(parts, before, replanned, old_again)
        await shown_with(before, replanned, current_again)
        again_used = await before.fill_album(replanned, "a use")
        assert again_used is not None and again_used.outcome == "filled"
        assert await numbers(parts, replanned) == [1, 2, 3]
        assert taken[2] not in (await placed(parts, current_again)).values()
        assert await parts.engine.removed_record(str(old_again.ref)) is None


# --- the upgrade to schema 47, with representative state ---------------------------------


def as_schema_46(database: Path, planned: str, written_ref: str) -> None:
    """Turn a database back into the shape schema 46 had, as an earlier version left it: the
    dry run's columns, the album ``planned`` as a dry run's plan to fill it, a track list a
    dry run found changes in, and the removed settings' saved values."""
    conn = sqlite3.connect(database, isolation_level=None)
    try:
        conn.execute("ALTER TABLE album_matches ADD COLUMN planned INTEGER NOT NULL DEFAULT 0")
        conn.execute("ALTER TABLE album_matches ADD COLUMN cleaned_at REAL")
        conn.execute(
            "UPDATE album_matches SET outcome = 'filled', planned = 1, reason = 'would fill'"
            " WHERE album_id = ?",
            [planned],
        )
        conn.execute(
            "INSERT INTO release_refreshes (ref, checked_at, outcome) VALUES (?, 1, 'pending')"
            " ON CONFLICT (ref) DO UPDATE SET outcome = 'pending'",
            [written_ref],
        )
        conn.execute(
            "INSERT OR REPLACE INTO saved_settings VALUES ('fill', 'library_pass', '\"dry_run\"',"
            " 0, 'admin')"
        )
        # (Before 0053: no taste tables.)
        before_0053(conn)
        # (Before 0052: the earlier built-in libraries.)
        before_0052(conn)
        # (Before 0051: no album grouping noted.)
        conn.execute("DROP TABLE album_grouping")
        # (Before 0048: no album pass.)
        conn.execute("DROP TABLE album_artist_lists")
        conn.execute("ALTER TABLE artist_lists DROP COLUMN album_state")
        conn.execute("DROP INDEX artist_lists_discard")
        conn.execute("ALTER TABLE artist_lists DROP COLUMN discard")
        conn.execute("DROP INDEX artist_lists_song")
        conn.execute("ALTER TABLE placeholders DROP COLUMN retag")
        conn.execute("PRAGMA user_version = 46")
    finally:
        conn.close()


def matches(database: Path) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(database)
    try:
        return conn.execute(
            "SELECT album_id, outcome, reason, release_ref, plan FROM album_matches"
            " ORDER BY album_id"
        ).fetchall()
    finally:
        conn.close()


@pytest.mark.anyio
async def test_the_upgrade_keeps_plans_written_songs_and_unfinished_replacements_working(
    navidrome: NavidromeInstance, tmp_path: Path
) -> None:
    """A database at schema 46 with a dry run's plan, a release written with its song IDs,
    a part of it, and a replacement left unfinished: the upgrade converts it once (a second
    start changes nothing), and afterwards the plan is shown complete and filled on a use,
    the written songs keep their IDs, the part stays a part, and Shijhon finishes the
    replacement."""
    planned_title, written_title, changed_title = "I Up Planned", "I Up Written", "I Up Changed"
    planned_id = owned_album(navidrome, planned_title)
    written_id = owned_album(navidrome, written_title)
    changed_id = owned_album(navidrome, changed_title)
    planned = edition("i-up-p", 3, planned_title)
    written = edition("i-up-w", 3, written_title)
    old, new = edition("i-up-a", 3, changed_title), edition("i-up-b", 4, changed_title)
    releases = (planned, written, old, new)
    database = tmp_path / "shijhon.sqlite3"
    async with engine_for(navidrome, tmp_path) as parts:
        await parts.engine.load_removed()
        fills = fills_for(parts.engine, parts.store, parts.navidrome, *releases)
        await shown_with(fills, planned_id, planned)
        await shown_with(fills, written_id, written)
        assert (await fills.fill_album(written_id, "a use") or Decision("", "")).outcome == (
            "filled"
        )
        rows = await parts.store.fetchall(
            "SELECT song_id FROM placeholders WHERE release_ref = ? ORDER BY track",
            [str(written.ref)],
        )
        written_songs = [str(r["song_id"]) for r in rows]
        await parts.store.execute(
            "INSERT INTO album_matches (album_id, scope, outcome, release_ref, reason,"
            " checked_at) VALUES ('a-part', ?, 'review', ?, ?, 1)",
            [fills.scope, str(written.ref),
             f"part of {EDITIONS_ARTIST} - {written_title} (album {written_id}): completed there"],
        )  # fmt: skip
        await shown_with(fills, changed_id, old)
        assert (await fills.fill_album(changed_id, "a use") or Decision("", "")).outcome == (
            "filled"
        )
        cleanup = cleanup_for(parts.engine, navidrome, tmp_path, fills)
        changed = await fills.change_edition(changed_id, str(new.ref), cleanup.take_out_now)
        assert changed.outcome == "deferred"
        await parts.store.execute(  # (what an earlier version's stopped change left)
            "INSERT INTO release_replacements (album_id, scope, old_ref, new_ref, started_at,"
            " retry_at) VALUES (?, ?, ?, ?, 1, 1)",
            [changed_id, fills.scope, str(old.ref), str(new.ref)],
        )
    as_schema_46(database, planned_id, str(written.ref))
    async with engine_for(navidrome, tmp_path) as parts:  # the first start of the upgrade
        once = matches(database)
    async with engine_for(navidrome, tmp_path) as parts:  # a later start: nothing again
        assert matches(database) == once
        found = {row[0]: row[1:] for row in once}
        assert found[planned_id][:2] == ("deferred", "")
        assert found[written_id][0] == "filled"
        assert (found[changed_id][0], found[changed_id][2]) == ("deferred", str(new.ref))
        assert found["a-part"][0] == "review"
        refreshed = await parts.store.fetchone(
            "SELECT outcome FROM release_refreshes WHERE ref = ?", [str(written.ref)]
        )
        assert refreshed is None
        saved = await parts.store.fetchone(
            "SELECT 1 FROM saved_settings WHERE section = 'fill' AND key = 'library_pass'"
        )
        assert saved is None
        version = await parts.store.fetchone("PRAGMA user_version")
        assert version is not None and int(version[0]) == latest_schema()
        await parts.engine.load_removed()
        fills = fills_for(parts.engine, parts.store, parts.navidrome, *releases)
        # The plan: shown complete, and filled on a use.
        shown = await fills._shown(planned_id)
        assert shown is not None and str(shown.release_ref) == str(planned.ref)
        used = await fills.fill_album(planned_id, "a use")
        assert used is not None and used.outcome == "filled"
        assert await numbers(parts, planned_id) == [1, 2, 3]
        # The written songs: as they were, with their IDs.
        rows = await parts.store.fetchall(
            "SELECT song_id FROM placeholders WHERE release_ref = ? ORDER BY track",
            [str(written.ref)],
        )
        assert [str(r["song_id"]) for r in rows] == written_songs
        assert await numbers(parts, written_id) == [1, 2, 3]
        # The replacement an earlier version left unfinished: finished by Shijhon.
        await fills.replacements.load()
        await fills.replacements.settle(changed_id)
        assert await fills.replacements.unfinished(changed_id) is None
        assert (await match(parts, changed_id))["outcome"] == "filled"
        assert await numbers(parts, changed_id) == [1, 2, 3, 4]


@pytest.mark.anyio
@pytest.mark.parametrize("all_gone", [False, True])
async def test_repair_missing_preserves_the_surviving_album(
    navidrome: NavidromeInstance,
    tmp_path: Path,
    all_gone: bool,
) -> None:
    state = tmp_path
    title = f"I Repair {all_gone}"
    paths = write_album(
        navidrome.music,
        Album(
            EDITIONS_ARTIST, title, tuple(Track(f"{title} Song {n}", n, seconds=3) for n in (1, 2))
        ),
    )
    navidrome.scan(full=True)
    ident = owned_album_id(navidrome, title)
    release = edition(f"repair-{int(all_gone)}", 4, title)
    async with engine_for(navidrome, state) as parts:
        fills = fills_for(parts.engine, parts.store, parts.navidrome, release)
        await shown_with(fills, ident, release)
        await fills.fill_album(ident, "a test")
        for path in paths if all_gone else paths[1:]:
            path.unlink()
        navidrome.scan(full=True)
        refresh = Refresh(parts.store, parts.navidrome, parts.engine, Editions(release))
        lists = TrackLists(parts.store, refresh, fills)
        now = time.time() + 40 * 86400
        lists.clock = lambda: now
        counts = await lists.run(run_seconds=21600)
        assert counts and counts.get("refused") == 1
        gaps = await inspect_album(parts.store, parts.navidrome, ident, str(release.ref))
        assert gaps and not gaps.blocked
        assert gaps.titles == [
            t.title for t in (release.tracks[:2] if all_gone else release.tracks[1:2])
        ]
        assert not await lists.run(run_seconds=21600)
        if all_gone:
            # Previously flagged albums have no fingerprint. Recheck soon, never write yet.
            await parts.store.execute(
                "UPDATE release_refreshes SET reason=? WHERE ref=?",
                [FILES_CHANGED, str(release.ref)],
            )
            counts = await lists.run(run_seconds=21600)
            assert counts and counts.get("refused") == 1
            assert not await lists.run(run_seconds=21600)
            now += 7200
            counts = await lists.run(run_seconds=21600)
            assert counts and counts.get("added") == 2, counts
        else:
            await fills.keep_as_is(ident, reopen=False, expected=None)
            cleanup = cleanup_for(parts.engine, navidrome, state, fills)
            cleanup.mode, cleanup.fills, cleanup.unused_days = "on", True, 0
            cleaned = await cleanup.sweep()
            assert cleaned.listed and not cleaned.listed.refused
            assert not cleaned.listed.unused and cleaned.listed.due[0].kept
            now += 7200
            counts = await lists.run(run_seconds=21600)
            assert counts and not counts.get("added")
            assert gaps == await inspect_album(
                parts.store, parts.navidrome, ident, str(release.ref)
            )
            await fills.keep_as_is(ident, reopen=True, expected=None)
            one, two, *others = release.tracks
            for other in (
                replace(two, title="Another song"),
                replace(two, number=one.number),
                replace(two, isrc="XXABC9900001"),
                replace(two, duration_ms=120000),
            ):
                changed = replace(release, tracks=(one, other, *others))
                assert not gaps.confirms(changed, automatic=False)
            altered = replace(release, tracks=(one, replace(two, number=5), *others))
            wrong = Refresh(parts.store, parts.navidrome, parts.engine, Editions(altered))
            with pytest.raises(ChoiceRefused, match="catalog"):
                await fills.repair_missing(ident, wrong, snapshot=gaps.state)

            async def fail(step: str) -> None:
                if step == "verified":
                    raise MaterializeError("interrupted repair")

            parts.engine.step = fail
            with pytest.raises(MaterializeError, match="interrupted repair"):
                await fills.repair_missing(ident, refresh, snapshot=gaps.state)
            parts.engine.step = None
            assert not await parts.store.fetchall("SELECT * FROM pending_placeholders")
            assert gaps == await inspect_album(
                parts.store, parts.navidrome, ident, str(release.ref)
            )
            assert await fills.repair_missing(ident, refresh, snapshot=gaps.state) == 1
        assert (await match(parts, ident))["outcome"] == "filled"
        assert await numbers(parts, ident) == [1, 2, 3, 4]
        assert gaps.present < set(await parts.engine._album_state(ident))
        assert not await fills.files_changed(ident, str(release.ref))
        with pytest.raises(ChoiceRefused):
            await fills.repair_missing(ident, refresh, snapshot=gaps.state)

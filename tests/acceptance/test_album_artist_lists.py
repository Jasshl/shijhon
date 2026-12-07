"""Albums credited to several artists in one text, listed under each of them (the artist
lists' album pass, owner 2026-12-04), against a real Navidrome.

An album whose album artist text is "A & B" gets the list of album artists on every song
- library files, Shijhon's placeholders and its delivered audio - from the album's own
release, also when one track has a guest and when its songs were given their own lists one
by one before: its album and song IDs, the credit it shows and the guests' credits stay. A
band the catalog names as one artist is left as it is; an album that cannot be listed whole
is given back as it was; a name whose letter case differs in Navidrome's index is found.
"""

from __future__ import annotations

import json
import shutil
import signal
import sys
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import anyio
import pytest
from mutagen.flac import FLAC

from shijhon.artist_lists.files import LibraryFiles, ListError
from shijhon.artist_lists.names import listed
from shijhon.artist_lists.repair import ArtistLists
from shijhon.artist_lists.sources import Resolution, Sources, Subject
from shijhon.catalog.model import CatalogRef, CatalogRelease, release_data
from shijhon.music_imports import tagmap
from shijhon.placeholders.engine import ReplaceError
from tests.harness.engine import EngineParts, catalog_release, engine_for
from tests.harness.library import Album, Track, frequency_for, tone, write_album
from tests.harness.navidrome import NavidromeInstance

pytestmark = pytest.mark.anyio

QUERY = "SELECT * FROM artist_lists"


class Listing(Sources):
    """The catalogs: the songs' own lists as given (by their joined text), the album's from
    its recorded release (the real ``Sources`` without a catalog)."""

    def __init__(self, store: Any, lists: Mapping[str, Sequence[str]]) -> None:
        super().__init__(store, None, None)
        self.lists = dict(lists)

    async def resolve(
        self, subject: Subject, *, link: bool = True, skips: Any = None
    ) -> Resolution:
        names = self.lists.get(subject.artist)
        spelled = listed(subject.artist, names) if names else None
        if spelled is None:
            return Resolution("unresolved")
        return Resolution("resolved", tuple(spelled), "link")


@dataclass
class World:
    parts: EngineParts
    files: LibraryFiles
    lists: ArtistLists


@asynccontextmanager
async def world_for(
    nd: NavidromeInstance,
    state: Path,
    lists: Mapping[str, Sequence[str]],
    *,
    report: bool = False,
    library: bool = True,
) -> AsyncIterator[World]:
    async with engine_for(nd, state) as parts:
        files = LibraryFiles(
            nd.music, parts.store, parts.navidrome, parts.scans, not_in=("_shijhon", "_imports")
        )
        worker = ArtistLists(
            parts.navidrome,
            parts.store,
            Listing(parts.store, lists),
            files,
            placeholder_folder="_shijhon",
            engine=parts.engine,
            library=library,
            report=report,
            pause=0,
        )
        yield World(parts, files, worker)


def album_songs(nd: NavidromeInstance, album_id: str) -> dict[str, dict[str, Any]]:
    """The album's songs by title."""
    found = nd.native("GET", "song", params={"album_id": album_id, "_start": 0, "_end": 100})
    return {s["title"]: s for s in found.json() if not s.get("missing")}


def album_of(nd: NavidromeInstance, folder: str) -> str:
    found = nd.native("GET", "song", params={"_start": 0, "_end": 2000}).json()
    [album_id] = {s["albumId"] for s in found if s["path"].startswith(folder + "/")}
    return str(album_id)


def people(song: Mapping[str, Any], role: str = "artist") -> list[str]:
    return [p["name"] for p in song.get("participants", {}).get(role, [])]


def raw_tags(path: Path) -> dict[str, list[str]]:
    with open(path, "rb") as handle:
        audio = tagmap.parse(handle, path.suffix)
        return tagmap.raw(audio, tagmap.tags_of(audio, handle))


def albums_of_artist(nd: NavidromeInstance, name: str) -> set[str]:
    found = nd.native("GET", "artist", params={"_start": 0, "_end": 2000, "missing": "false"})
    [artist] = [a for a in found.json() if a["name"] == name]
    detail = nd.client().ok("getArtist", {"id": artist["id"]})["artist"]
    return {a["id"] for a in detail.get("album", [])}


def links_for(release: CatalogRelease, owned: list[dict[str, Any]]) -> dict[CatalogRef, str]:
    by_position = {(s["discNumber"], s["trackNumber"]): s["id"] for s in owned}
    return {t.ref: by_position[(t.disc, t.number)] for t in release.tracks
            if (t.disc, t.number) in by_position}  # fmt: skip


async def record_release(
    parts: EngineParts,
    album_id: str,
    title: str,
    artist: str,
    artists: tuple[str, ...],
    ref: str = "",
) -> None:
    """A release the background check filled into the owned album, as recorded."""
    release = replace(catalog_release(ref or f"rec-{album_id}", title, artist, 1), artists=artists)
    await parts.store.execute(
        "INSERT INTO releases (ref, folder, album_id, owned_album_id, title, artist,"
        " album_tags, data, created_at) VALUES (?, ?, ?, ?, ?, ?, '{}', ?, 0)",
        [str(release.ref), f"_shijhon/{ref or f'rec-{album_id}'}", album_id, album_id, title,
         artist, json.dumps(release_data(release))],
    )  # fmt: skip


@pytest.mark.parametrize("fmt", ["m4a", "flac", "mp3"])
async def test_a_co_credited_album_is_listed_under_each_artist_whatever_its_songs_credit(
    navidrome: NavidromeInstance, tmp_path: Path, fmt: str
) -> None:
    first, second, guest = f"Ash Vane {fmt.upper()}", "Bell Orrin", f"Kael Moss {fmt.upper()}"
    joined = f"{first} & {second}"
    title = f"Shared Night {fmt}"
    album = Album(
        joined,
        title,
        (
            Track("Night One", 1),
            Track("Night Two", 2, artists=(f"{joined} feat. {guest}",)),  # a guest
            Track("Night Three", 3),
        ),
        fmt=fmt,  # type: ignore[arg-type]
        folder=f"albums/{fmt}",
    )
    paths = write_album(navidrome.music, album)
    navidrome.scan(targets=[album.relative_folder])
    album_id = album_of(navidrome, album.relative_folder)
    tags = {p.name: raw_tags(p) for p in paths}
    release = replace(catalog_release(f"al-{fmt}", title, joined, 5), artists=(first, second))
    async with world_for(navidrome, tmp_path, {joined: [first, second]}) as world:
        # Before: its songs listed one by one (the guest's not), no release known yet.
        await world.lists.once()
        held = await world.parts.store.fetchone(
            "SELECT * FROM album_artist_lists WHERE album_id = ?", [album_id]
        )
        assert (held["state"], held["reason"]) == ("held", "no_list")
        # Its missing songs filled in from its release: a placeholder, and delivered audio.
        owned = await world.parts.engine.owned_album(album_id)
        made = await world.parts.engine.materialize(
            release, owned_album_id=album_id, links=links_for(release, owned.songs)
        )
        silent, delivered = (made.created[t.ref] for t in release.tracks[3:])
        audio = tmp_path / f"delivered.{fmt}"
        shutil.copyfile(tone(frequency_for("delivered", fmt), 3, fmt), audio)  # type: ignore[arg-type]
        await world.parts.engine.replace_with_delivered(delivered, audio)
        before = album_songs(navidrome, album_id)
        assert len(before) == 5
        assert all(people(s, "albumartist") == [joined] for s in before.values())
        await world.parts.store.execute("UPDATE album_artist_lists SET retry_at = 0")
        summary = await world.lists.once()
        record = await world.parts.store.fetchone(
            "SELECT * FROM album_artist_lists WHERE album_id = ?", [album_id]
        )
        rows = {
            r["path"].rsplit("/", 1)[-1]: r
            for r in await world.parts.store.fetchall(
                "SELECT * FROM artist_lists WHERE kind = 'file'"
            )
        }
        placeholder = await world.parts.engine.placeholder_row(delivered)
        after = album_songs(navidrome, album_id)
        detail = navidrome.client().ok("getAlbum", {"id": album_id})["album"]
        under = (albums_of_artist(navidrome, first), albums_of_artist(navidrome, second))
        world.lists.enabled = False
        await world.lists.once()
        undone = await world.parts.engine.placeholder_row(delivered)
    assert summary.album_sources["release"] >= 1, summary.line(False)
    assert (record["state"], record["source"]) == ("written", "release")
    assert json.loads(record["names"]) == [first, second]
    assert set(after) == set(before)
    for name, song in after.items():
        assert (song["id"], song["albumId"]) == (before[name]["id"], album_id), name
        assert song["artist"] == before[name]["artist"], name  # (the credit it shows)
        assert song["albumArtist"] == before[name]["albumArtist"], name
        assert people(song, "albumartist") == [first, second], name
    assert people(after["Night Two"]) == people(before["Night Two"])  # (the guest's credit)
    assert guest in people(after["Night Two"])
    assert people(after["Night One"]) == [first, second]  # (its own list, written before)
    assert [a["name"] for a in detail["artists"]] == [first, second]
    assert album_id in under[0] and album_id in under[1]
    # One record a file: its own list and the album's, undone together.
    one = rows["1-01 Night One." + fmt]
    assert (one["state"], one["album_state"]) == ("written", "written")
    assert json.loads(one["previous"]) == {"artists": None, "albumartists": None}
    two = rows["1-02 Night Two." + fmt]
    assert (two["state"], two["album_state"]) == ("unresolved", "written")
    assert json.loads(placeholder["tags"])["albumartists"] == [first, second]
    assert placeholder["state"] == "delivered"
    # Turned off: the files as they were, the delivered audio without the album's list.
    for path in paths:
        assert raw_tags(path) == tags[path.name], path.name
    assert "albumartists" not in json.loads(undone["tags"])
    back = album_songs(navidrome, album_id)
    assert {s["id"] for s in back.values()} == {s["id"] for s in before.values()}
    assert people(back["Night One"], "albumartist") == [joined]
    assert silent in {s["id"] for s in back.values()}


async def test_a_name_whose_case_differs_in_navidrome_s_index_is_found(
    navidrome: NavidromeInstance, tmp_path: Path
) -> None:
    """Navidrome keeps names that differ only in letter case as one artist: an album
    whose album artist tag spells the credit otherwise than its songs is a candidate too,
    and each file keeps its own spelling."""
    album = Album(
        "Rook Tam, Ivy Sel",
        "Index Spelling",
        (Track("Index One", 1, artists=("ROOK TAM, Ivy Sel",)), Track("Index Two", 2)),
        folder="case/a",
    )
    paths = write_album(navidrome.music, album)
    navidrome.scan(targets=["case/a"])
    album_id = album_of(navidrome, "case/a")
    before = album_songs(navidrome, album_id)
    assert before["Index One"]["artist"] == "ROOK TAM, Ivy Sel"
    assert before["Index One"]["albumArtist"] == "Rook Tam, Ivy Sel"  # (one artist in the index)
    names = ["Rook Tam", "Ivy Sel"]
    lists = {"ROOK TAM, Ivy Sel": names, "Rook Tam, Ivy Sel": names}
    async with world_for(navidrome, tmp_path, lists) as world:
        await world.lists.once()
        rows = {
            r["path"]: r
            for r in await world.parts.store.fetchall("SELECT * FROM artist_lists")
            if r["path"].startswith("case/")
        }
    assert [rows[f"case/a/1-0{n}.flac"]["state"] for n in ("1 Index One", "2 Index Two")
            ] == ["written", "written"]  # fmt: skip
    assert raw_tags(paths[0])["artists"] == ["ROOK TAM", "Ivy Sel"]  # (its own spelling)
    assert raw_tags(paths[1])["artists"] == names
    for name, after in album_songs(navidrome, album_id).items():
        assert after["albumId"] == album_id, name
        assert [n.casefold() for n in people(after)] == ["rook tam", "ivy sel"], name
        assert [n.casefold() for n in people(after, "albumartist")] == ["rook tam", "ivy sel"]


async def test_a_band_the_catalog_names_as_one_artist_is_left_as_it_is(
    navidrome: NavidromeInstance, tmp_path: Path
) -> None:
    band = "Salt, Ash & Ember"
    album = Album(band, "Embers", (Track("Ember One", 1), Track("Ember Two", 2)), folder="band/a")
    paths = write_album(navidrome.music, album)
    navidrome.scan(targets=["band/a"])
    album_id = album_of(navidrome, "band/a")
    tags = {p.name: raw_tags(p) for p in paths}
    async with world_for(navidrome, tmp_path, {}) as world:
        await record_release(world.parts, album_id, "Embers", band, (band,))
        await world.lists.once()
        record = await world.parts.store.fetchone(
            "SELECT * FROM album_artist_lists WHERE album_id = ?", [album_id]
        )
    assert (record["state"], record["reason"]) == ("held", "one_artist")
    for path in paths:
        assert raw_tags(path) == tags[path.name]
    assert all(
        people(s, "albumartist") == [band] for s in album_songs(navidrome, album_id).values()
    )


async def test_a_release_that_credits_others_holds_the_album_until_its_match_changes(
    navidrome: NavidromeInstance, tmp_path: Path
) -> None:
    """A release whose artists differ from the album's text holds it, although its songs
    agree on a list (never left to them); a new match decides it again at once."""
    first, second = "Tove Garr", "Ulla Penn"
    joined = f"{first} & {second}"
    album = Album(
        joined, "Held Back", (Track("Back One", 1), Track("Back Two", 2)), folder="hold/a"
    )
    paths = write_album(navidrome.music, album)
    for path in paths:  # (its songs listed already: they agree)
        edited(path, artists=[first, second])
    navidrome.scan(targets=["hold/a"])
    album_id = album_of(navidrome, "hold/a")
    assert all(
        people(s) == [first, second] and people(s, "albumartist") == [joined]
        for s in album_songs(navidrome, album_id).values()
    )
    tags = {p.name: raw_tags(p) for p in paths}
    async with world_for(navidrome, tmp_path, {joined: [first, second]}) as world:
        await record_release(
            world.parts, album_id, "Held Back", joined, (first, second, "Odo Fell"), ref="cat:x"
        )
        await world.lists.once()
        held = await world.parts.store.fetchone(
            "SELECT * FROM album_artist_lists WHERE album_id = ?", [album_id]
        )
        unchanged = {p.name: raw_tags(p) for p in paths}
        # The album matched again, to a release of its two artists: due at once.
        await world.parts.store.execute("DELETE FROM releases WHERE folder = '_shijhon/cat:x'")
        await record_release(world.parts, album_id, "Held Back", joined, (first, second))
        await world.lists.once()
        record = await world.parts.store.fetchone(
            "SELECT * FROM album_artist_lists WHERE album_id = ?", [album_id]
        )
    assert (held["state"], held["reason"]) == ("held", "release_differs")
    assert unchanged == tags
    assert (record["state"], record["source"]) == ("written", "release")
    for song in album_songs(navidrome, album_id).values():
        assert people(song, "albumartist") == [first, second]


async def test_report_mode_counts_the_album_it_would_list_and_changes_nothing(
    navidrome: NavidromeInstance, tmp_path: Path
) -> None:
    first, second = "Nell Quarry", "Oren Pask"
    joined = f"{first} & {second}"
    album = Album(
        joined,
        "Counted",
        (Track("Count One", 1), Track("Count Two", 2, artists=(f"{joined} feat. Pia Rue",))),
        folder="report/a",
    )
    plain = Album(  # (one the song pass lists: counted once too)
        joined,
        "Counted Plain",
        (Track("Plain One", 1), Track("Plain Two", 2)),
        write_album_artist=False,
        folder="report/b",
    )
    paths = write_album(navidrome.music, album) + write_album(navidrome.music, plain)
    navidrome.scan(targets=["report/a", "report/b"])
    album_id = album_of(navidrome, "report/a")
    tags = {p.name: raw_tags(p) for p in paths}
    async with world_for(navidrome, tmp_path, {joined: [first, second]}, report=True) as world:
        await record_release(world.parts, album_id, "Counted", joined, (first, second))
        await record_release(
            world.parts, album_of(navidrome, "report/b"), "Counted Plain", joined, (first, second)
        )
        summary = await world.lists.once()
        recorded = await world.parts.store.fetchall("SELECT * FROM album_artist_lists")
    assert summary.album_sources["release"] == 1 and summary.albums == 2
    assert "album(s) also listed under each artist" in summary.line(True)
    assert recorded == []
    for path in paths:
        assert raw_tags(path) == tags[path.name]


async def test_a_report_with_the_music_folder_setting_off_counts_the_album_as_gated(
    navidrome: NavidromeInstance, tmp_path: Path
) -> None:
    """A report while music folder files are not allowed: an album its songs' pass would
    list counts among those the setting would list; a remembered album whose songs are
    gone keeps its record (a report deletes nothing)."""
    first, second = "Ivo Brann", "Jun Selk"
    joined = f"{first} & {second}"
    album = Album(
        joined,
        "Gated Plain",
        (Track("Gate One", 1), Track("Gate Two", 2)),
        write_album_artist=False,
        folder="report/gated",
    )
    paths = write_album(navidrome.music, album)
    navidrome.scan(targets=["report/gated"])
    tags = {p.name: raw_tags(p) for p in paths}
    async with world_for(
        navidrome, tmp_path, {joined: [first, second]}, report=True, library=False
    ) as world:
        await world.parts.store.execute(
            "INSERT INTO album_artist_lists (album_id, artist, state, reason, names,"
            " updated_at, retry_at) VALUES ('gone-album', ?, 'failed', 'interrupted', ?, 0, 0)",
            [joined, json.dumps([first, second])],
        )
        summary = await world.lists.once()
        kept = await world.parts.store.fetchone(
            "SELECT * FROM album_artist_lists WHERE album_id = 'gone-album'"
        )
    assert summary.albums == 0 and summary.albums_gated["songs"] == 1
    assert "more album(s) would be listed with the music folder setting on" in summary.line(True)
    assert kept is not None
    for path in paths:
        assert raw_tags(path) == tags[path.name]


async def test_an_album_whose_write_fails_halfway_is_finished_by_the_next_pass(
    navidrome: NavidromeInstance, tmp_path: Path
) -> None:
    """Each file's write stands on its own: one that fails waits for the next pass, which
    gives the album's list to the rest; turned off, every file is as it was."""
    first, second = "Vey Holm", "Wyn Ash"
    joined = f"{first} & {second}"
    album = Album(
        joined,
        "Half Way",
        (
            Track("Half One", 1),
            Track("Half Two", 2, artists=(f"{joined} feat. Odo Fell",)),
            Track("Half Three", 3),
        ),
        fmt="m4a",
        write_album_artist=False,  # (the album artist Navidrome shows: pinned, then not)
        folder="halfway/a",
    )
    paths = write_album(navidrome.music, album)
    tags = {p.name: raw_tags(p) for p in paths}
    navidrome.scan(targets=["halfway/a"])
    album_id = album_of(navidrome, "halfway/a")
    before = album_songs(navidrome, album_id)
    async with world_for(navidrome, tmp_path, {joined: [first, second]}) as world:
        await world.lists.once()  # (the songs' own lists first: no release yet)
        await record_release(world.parts, album_id, "Half Way", joined, (first, second))
        writes = 0

        async def second_fails(step: str) -> None:
            nonlocal writes
            if step == "write staged":
                writes += 1
                if writes == 2:
                    raise ListError("not_confirmed")

        world.files.step = second_fails
        summary = await world.lists.once()  # (due at once: its releases changed)
        world.files.step = None
        record = await world.parts.store.fetchone(
            "SELECT * FROM album_artist_lists WHERE album_id = ?", [album_id]
        )
        assert (record["state"], record["reason"]) == ("failed", "not_confirmed")
        assert summary.album_failed["not_confirmed"] == 1
        halfway = album_songs(navidrome, album_id)
        listed = [n for n, s in halfway.items() if people(s, "albumartist") == [first, second]]
        assert len(listed) == 2  # (the others' writes stand)
        await world.parts.store.execute("UPDATE album_artist_lists SET retry_at = 0")
        await world.lists.once()
        record = await world.parts.store.fetchone(
            "SELECT * FROM album_artist_lists WHERE album_id = ?", [album_id]
        )
        after = album_songs(navidrome, album_id)
        world.lists.enabled = False
        await world.lists.once()
    assert record["state"] == "written"
    for name, song in after.items():
        assert (song["id"], song["albumId"]) == (before[name]["id"], album_id)
        assert people(song, "albumartist") == [first, second], name
    for path in paths:
        assert raw_tags(path) == tags[path.name], path.name  # (turned off: as they were)


async def test_a_placeholder_that_cannot_be_rewritten_now_gets_the_list_at_the_next_pass(
    navidrome: NavidromeInstance, tmp_path: Path
) -> None:
    first, second = "Lark Fen", "Moss Hale"
    joined = f"{first} & {second}"
    album = Album(joined, "Shore Fill", (Track("Fill One", 1),), folder="fill/a")
    paths = write_album(navidrome.music, album)
    navidrome.scan(targets=["fill/a"])
    album_id = album_of(navidrome, "fill/a")
    tags = {p.name: raw_tags(p) for p in paths}
    release = replace(catalog_release("fill-a", "Shore Fill", joined, 2), artists=(first, second))
    async with world_for(navidrome, tmp_path, {}) as world:
        owned = await world.parts.engine.owned_album(album_id)
        made = await world.parts.engine.materialize(
            release, owned_album_id=album_id, links=links_for(release, owned.songs)
        )
        [placeholder] = made.created.values()
        relist = world.parts.engine.list_album_artists_of

        async def failing(song_id: str, names: Any, *, force: bool = False) -> bool:
            raise ReplaceError("cannot write the placeholder (OSError)")

        world.parts.engine.list_album_artists_of = failing  # type: ignore[method-assign]
        summary = await world.lists.once()
        record = await world.parts.store.fetchone(
            "SELECT * FROM album_artist_lists WHERE album_id = ?", [album_id]
        )
        receipts = await world.parts.store.fetchall(
            "SELECT * FROM artist_lists WHERE kind = 'placeholder'"
        )
        assert summary.album_failed["placeholder"] == 1
        assert (record["state"], record["reason"]) == ("failed", "placeholder")
        assert receipts == []  # (nothing given: nothing recorded)
        assert all(raw_tags(p)["albumartists"] == [first, second] for p in paths)
        stored = await world.parts.store.fetchone(
            "SELECT album_tags FROM releases WHERE ref = ?", [str(release.ref)]
        )
        assert json.loads(stored["album_tags"])["albumartists"] == [first, second]
        world.parts.engine.list_album_artists_of = relist  # type: ignore[method-assign]
        await world.parts.store.execute("UPDATE album_artist_lists SET retry_at = 0")
        await world.lists.once()
        record = await world.parts.store.fetchone(
            "SELECT * FROM album_artist_lists WHERE album_id = ?", [album_id]
        )
        row = await world.parts.engine.placeholder_row(placeholder)
        shown = album_songs(navidrome, album_id)
        # Turned off: the files as they were, the placeholder's and the release's list out.
        world.lists.enabled = False
        await world.lists.once()
        back = await world.parts.engine.placeholder_row(placeholder)
        stored = await world.parts.store.fetchone(
            "SELECT album_tags FROM releases WHERE ref = ?", [str(release.ref)]
        )
    assert record["state"] == "written"
    assert json.loads(row["tags"])["albumartists"] == [first, second]
    assert all(people(s, "albumartist") == [first, second] for s in shown.values())
    for path in paths:
        assert raw_tags(path) == tags[path.name]
    assert "albumartists" not in json.loads(back["tags"])
    assert "albumartists" not in json.loads(stored["album_tags"])


ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("step", ["write committed", "write verified"])
async def test_an_album_pass_killed_between_its_writes_is_finished_by_the_next(
    navidrome: NavidromeInstance, tmp_path: Path, step: str
) -> None:
    """A hard stop after the first file's write (or during it), before the rest and the
    placeholder: the next start puts right what the stop left and the next pass gives the
    list to the others; turned off, every file is as it was."""
    first, second = "Ula Brin", "Teo Marsh"
    joined = f"{first} & {second}"
    folder = "stop/" + step.replace(" ", "-")
    title = f"Stop Way {step}"
    album = Album(joined, title, (Track("Stop One", 1), Track("Stop Two", 2)), folder=folder)
    paths = write_album(navidrome.music, album)
    tags = {p.name: raw_tags(p) for p in paths}
    navidrome.scan(targets=[folder])
    album_id = album_of(navidrome, folder)
    release = replace(catalog_release(f"stop-{step}", title, joined, 3), artists=(first, second))
    async with world_for(navidrome, tmp_path, {}) as world:
        owned = await world.parts.engine.owned_album(album_id)
        made = await world.parts.engine.materialize(
            release, owned_album_id=album_id, links=links_for(release, owned.songs)
        )
        [placeholder] = made.created.values()
    spec = {
        "url": navidrome.base_url,
        "music": str(navidrome.music),
        "database": str(tmp_path / "shijhon.sqlite3"),
        "kill_at": step,
        "action": "artist_list",
        "lists": {},
    }
    with anyio.fail_after(180):
        done = await anyio.run_process(
            [sys.executable, "-m", "tests.harness.killed", json.dumps(spec)], cwd=ROOT, check=False
        )
    assert done.returncode == -signal.SIGKILL, done.stderr.decode()[-3000:]
    async with world_for(navidrome, tmp_path, {}) as world:
        assert "albumartists" not in json.loads(
            (await world.parts.engine.placeholder_row(placeholder))["tags"]
        )  # (the stop came before it)
        await world.lists.once()
        record = await world.parts.store.fetchone(
            "SELECT * FROM album_artist_lists WHERE album_id = ?", [album_id]
        )
        shown = album_songs(navidrome, album_id)
        row = await world.parts.engine.placeholder_row(placeholder)
        world.lists.enabled = False
        await world.lists.once()
    assert record["state"] == "written"
    assert len(shown) == 3
    assert all(people(s, "albumartist") == [first, second] for s in shown.values())
    assert json.loads(row["tags"])["albumartists"] == [first, second]
    for path in paths:
        assert raw_tags(path) == tags[path.name]


@pytest.mark.parametrize("then", ["off", "a pass, then off"])
async def test_release_tags_given_right_before_a_hard_stop_are_taken_back_when_off(
    navidrome: NavidromeInstance, tmp_path: Path, then: str
) -> None:
    """Killed after the album's release got the list in its album tags, before the album's
    record: the release's receipt was written first, so turning the setting off takes the
    list out of the release too, also after another pass."""
    first, second = "Wren Hallow", "Yve Corran"
    joined = f"{first} & {second}"
    folder = "stop/tags-" + then.replace(" ", "-").replace(",", "")
    title = f"Tag Stop {then}"
    album = Album(joined, title, (Track("Tag One", 1), Track("Tag Two", 2)), folder=folder)
    paths = write_album(navidrome.music, album)
    tags = {p.name: raw_tags(p) for p in paths}
    navidrome.scan(targets=[folder])
    album_id = album_of(navidrome, folder)
    release = replace(
        catalog_release(f"tags-{len(then)}", title, joined, 3), artists=(first, second)
    )
    async with world_for(navidrome, tmp_path, {}) as world:
        owned = await world.parts.engine.owned_album(album_id)
        made = await world.parts.engine.materialize(
            release, owned_album_id=album_id, links=links_for(release, owned.songs)
        )
        [placeholder] = made.created.values()
    spec = {
        "url": navidrome.base_url,
        "music": str(navidrome.music),
        "database": str(tmp_path / "shijhon.sqlite3"),
        "kill_at": "album releases tagged",
        "action": "artist_list",
        "lists": {},
    }
    with anyio.fail_after(180):
        done = await anyio.run_process(
            [sys.executable, "-m", "tests.harness.killed", json.dumps(spec)], cwd=ROOT, check=False
        )
    assert done.returncode == -signal.SIGKILL, done.stderr.decode()[-3000:]
    async with world_for(navidrome, tmp_path, {}) as world:
        ref = str(release.ref)
        stored = await world.parts.store.fetchone(
            "SELECT album_tags FROM releases WHERE ref = ?", [ref]
        )
        assert json.loads(stored["album_tags"])["albumartists"] == [first, second]
        if then != "off":
            await world.lists.once()
        world.lists.enabled = False
        await world.lists.once()
        stored = await world.parts.store.fetchone(
            "SELECT album_tags FROM releases WHERE ref = ?", [ref]
        )
        row = await world.parts.engine.placeholder_row(placeholder)
    assert "albumartists" not in json.loads(stored["album_tags"])
    assert "albumartists" not in json.loads(row["tags"])
    for path in paths:
        assert raw_tags(path) == tags[path.name]


async def test_a_fill_that_copied_the_album_list_loses_it_when_turned_off(
    navidrome: NavidromeInstance, tmp_path: Path
) -> None:
    """A release filled into the album after the pass listed it takes the list from the
    owned songs (its album tags, its placeholders): turned off, Shijhon's own songs and
    release lose it with the files."""
    first, second = "Abel Strand", "Bea Morrow"
    joined = f"{first} & {second}"
    title = "Filled Later"
    album = Album(joined, title, (Track("Fill One", 1), Track("Fill Two", 2)), folder="fill/a")
    paths = write_album(navidrome.music, album)
    tags = {p.name: raw_tags(p) for p in paths}
    navidrome.scan(targets=["fill/a"])
    album_id = album_of(navidrome, "fill/a")
    release = replace(catalog_release("fill-later", title, joined, 3), artists=(first, second))
    async with world_for(navidrome, tmp_path, {joined: [first, second]}) as world:
        await world.lists.once()  # (no release yet: the songs' list, given to the album)
        assert all(raw_tags(p)["albumartists"] == [first, second] for p in paths)
        owned = await world.parts.engine.owned_album(album_id)
        made = await world.parts.engine.materialize(
            release, owned_album_id=album_id, links=links_for(release, owned.songs)
        )
        [placeholder] = made.created.values()
        copied = await world.parts.engine.placeholder_row(placeholder)
        stored = await world.parts.store.fetchone(
            "SELECT album_tags FROM releases WHERE ref = ?", [str(release.ref)]
        )
        assert json.loads(stored["album_tags"])["albumartists"] == [first, second]
        world.lists.enabled = False
        await world.lists.once()
        row = await world.parts.engine.placeholder_row(placeholder)
        stored = await world.parts.store.fetchone(
            "SELECT album_tags FROM releases WHERE ref = ?", [str(release.ref)]
        )
        shown = album_songs(navidrome, album_id)
    assert json.loads(copied["tags"])["albumartists"] == [first, second]
    assert "albumartists" not in json.loads(row["tags"])
    assert "albumartists" not in json.loads(stored["album_tags"])
    for path in paths:
        assert raw_tags(path) == tags[path.name]
    assert len(shown) == 3 and all(people(s, "albumartist") == [joined] for s in shown.values())


@pytest.mark.parametrize("pass_", ["songs", "album"])
async def test_a_write_planned_before_the_music_folder_setting_went_off_is_not_made(
    navidrome_factory: Any, tmp_path: Path, pass_: str
) -> None:
    """The music folder's setting turned off while a pass is about to write a file (its
    plan made with the setting on): the file is left as it is."""
    navidrome: NavidromeInstance = navidrome_factory()  # (its own: the only file written)
    first, second = "Gil Farrow", "Hana Rusk"
    joined = f"{first} & {second}"
    folder = f"toggle/{pass_}"
    album = Album(joined, f"Toggled {pass_}", (Track("Toggle One", 1),), folder=folder)
    [path] = write_album(navidrome.music, album)
    if pass_ == "album":
        edited(path, artists=[first, second])  # (its own list: the album pass's alone)
    navidrome.scan(targets=[folder])
    album_id = album_of(navidrome, folder)
    tags = raw_tags(path)
    async with world_for(navidrome, tmp_path, {joined: [first, second]}) as world:
        if pass_ == "album":
            await record_release(world.parts, album_id, album.title, joined, (first, second))

        async def turned_off(step: str) -> None:
            if step == "write intended":
                world.lists.library = False  # (the dashboard, meanwhile)

        world.files.step = turned_off
        await world.lists.once()
        written = raw_tags(path)
        [row] = await world.parts.store.fetchall(
            "SELECT * FROM artist_lists WHERE path LIKE ?", [f"{folder}/%"]
        )
        record = await world.parts.store.fetchone(
            "SELECT * FROM album_artist_lists WHERE album_id = ?", [album_id]
        )
    assert written == tags
    assert row["state"] != "written" and row["album_state"] == ""
    if pass_ == "songs":
        assert row["reason"] == "not_allowed"
    else:
        assert (record["state"], record["reason"]) == ("failed", "not_allowed")


def edited(path: Path, **values: list[str]) -> None:
    """The owner's own change to a FLAC file's tags (a tagger's)."""
    tags = FLAC(path)
    tags.update(values)
    tags.save()


async def test_a_track_list_the_owner_changed_before_the_album_write_stays_when_turned_off(
    navidrome: NavidromeInstance, tmp_path: Path
) -> None:
    first, second = "Bryn Calder", "Isa Vell"
    joined = f"{first} & {second}"
    album = Album(
        joined,
        "Own Edit",
        (Track("Edit One", 1), Track("Edit Two", 2, artists=(f"{joined} feat. Rue Pell",))),
        folder="edit/a",
    )
    paths = write_album(navidrome.music, album)
    tags = {p.name: raw_tags(p) for p in paths}
    navidrome.scan(targets=["edit/a"])
    album_id = album_of(navidrome, "edit/a")
    async with world_for(navidrome, tmp_path, {joined: [first, second]}) as world:
        await world.lists.once()  # (the first song's own list; no album list yet)
        assert raw_tags(paths[0])["artists"] == [first, second]
        edited(paths[0], artists=[first, second, "Rue Pell"])  # (the owner's)
        navidrome.scan(targets=["edit/a"])
        own = raw_tags(paths[0])
        await record_release(world.parts, album_id, "Own Edit", joined, (first, second))
        await world.lists.once()
        listed = raw_tags(paths[0])
        world.lists.enabled = False
        await world.lists.once()
    assert listed["albumartists"] == [first, second]
    assert raw_tags(paths[0]) == own  # (the owner's list stays; Shijhon's album list goes)
    assert raw_tags(paths[1]) == tags[paths[1].name]


async def test_an_edit_while_the_undo_runs_is_kept(
    navidrome: NavidromeInstance, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner changes a file's artists list after the undo looked at it, before its
    copy is made: the undo leaves the file alone (the next one declines it)."""
    first, second = "Cass Orne", "Dov Leith"
    joined = f"{first} & {second}"
    album = Album(joined, "Late Edit", (Track("Late One", 1),), folder="edit/late")
    [path] = write_album(navidrome.music, album)
    navidrome.scan(targets=["edit/late"])
    async with world_for(navidrome, tmp_path, {joined: [first, second]}) as world:
        await world.lists.once()
        assert raw_tags(path)["artists"] == [first, second]
        undoable = world.lists._undoable

        async def then_edited(row: Any) -> str:
            why = await undoable(row)
            edited(path, artists=[second, first])  # (the owner's, right after the look)
            return why

        monkeypatch.setattr(world.lists, "_undoable", then_edited)
        world.lists.enabled = False
        await world.lists.once()
        monkeypatch.undo()
        kept = raw_tags(path)
        await world.parts.store.execute("UPDATE artist_lists SET retry_at = 0")  # (a day on)
        await world.lists.once()
        [row] = await world.parts.store.fetchall(
            "SELECT * FROM artist_lists WHERE path LIKE 'edit/late/%'"
        )
    assert kept["artists"] == [second, first]
    assert raw_tags(path)["artists"] == [second, first]
    assert (row["state"], row["reason"]) == ("declined", "changed")


async def test_a_file_the_owner_changed_after_the_album_write_keeps_it_after_a_track_write(
    navidrome: NavidromeInstance, tmp_path: Path
) -> None:
    first, second = "Coll Brae", "Nia Tarr"
    joined = f"{first} & {second}"
    album = Album(joined, "Late List", (Track("Late One", 1), Track("Late Two", 2)),
                  folder="edit/b")  # fmt: skip
    paths = write_album(navidrome.music, album)
    navidrome.scan(targets=["edit/b"])
    album_id = album_of(navidrome, "edit/b")
    async with world_for(navidrome, tmp_path, {}) as world:
        await record_release(world.parts, album_id, "Late List", joined, (first, second))
        await world.lists.once()  # (the album's list; the songs have none of their own)
        assert raw_tags(paths[0])["albumartists"] == [first, second]
        edited(paths[0], comment=["mine"])  # (the owner's)
        navidrome.scan(targets=["edit/b"])
        own = raw_tags(paths[0])
        listing = world.lists.sources
        assert isinstance(listing, Listing)
        listing.lists[joined] = [first, second]
        await world.parts.store.execute("UPDATE artist_lists SET retry_at = 0")
        await world.lists.once()  # (now their own lists)
        assert raw_tags(paths[0])["artists"] == [first, second]
        world.lists.enabled = False
        await world.lists.once()
    assert raw_tags(paths[0]) == own  # (the album list is the owner's file's now)

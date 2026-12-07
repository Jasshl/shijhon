"""Artist lists for files that name several artists in one text (``[catalog] artist_lists``,
on by default, applied at once).

A file whose only artist tag reads "Lumen Vale, Orrin Pike" makes Navidrome credit one
artist of that name (it splits " / ", " feat. ", "; " and the like, not a comma or "&"): no
page and no picture for either person. Shijhon gives such a file the multi-valued artists
tag (``ARTISTS``) when a catalog lists the song's artists and their names are exactly its
text (``names.listed``; the sources: ``sources.py``), so Navidrome credits each artist. The
artist text the file shows stays as it is. A file without an album artist tag also gets
the album artist Navidrome showed (that text), so its album stays the album; when every
song of an album gets the same list and the album's artist text is those names too, each
of them also gets the album artists list (``ALBUMARTISTS``), so the album is listed under
each person.

Albums (owner, 2026-12-04): an album whose album artist text may join several artists and
that Navidrome credits to that text alone is looked at as an album too, whatever its songs'
own credits (a guest on one track) and whether its songs were listed one by one before. Its
list comes from its own release (``Sources.album_releases`` and ``Sources.album``), else
from its songs' lists when they are all the same; both, they must agree. Every song of the
album then gets ``ALBUMARTISTS`` and nothing else (the album artist Navidrome showed where a
file has none): library files and imports as above, Shijhon's placeholders and its
delivered audio by the placeholder engine (``PlaceholderEngine.list_album_artists_of``).
Each song is written on its own, with its own receipt and its membership checked right
before (the orchestrator, 2026-12-04): each pass plans the album again from the tags as
they are and writes the songs that lack the list, so an album a failure or a stop left
partly listed is finished by a later pass, and nothing written is taken back for it (an
album never splits: Navidrome's album key is the album artist text, which stays). Each
album's outcome is kept (``album_artist_lists``): written once every present song has the
list, else held or failed with a reason and a retry time, and looked at again at once when
the releases it was decided by change. A file's own row keeps what was written to it
(``album_state``), so turning the setting off takes the album's list back with the rest,
and so does a placeholder's (kind 'placeholder') and the release's album tags (``tagged``,
recorded before they are written); so does a list a fill copied into that album's filled
releases and their placeholders. Turning the music folder setting off takes it back from
library files only.

After a start (once the start's own work is done) and then every few hours, at once when
the setting changes, a pass looks at the songs Navidrome credits to one artist whose name
has a separator: library files (``files.py``) and music imports' published files
(``music_imports/lists.py``); Shijhon's own placeholders are the credit repair's
(``placeholders/credits.py``). Each song's outcome is kept (``artist_lists``): a song
without a list, with differing lists, or whose file cannot take one is asked about again
after a while, not at every start; one asked about while a catalog failed, the next day.
Songs are asked about one at a time with a short pause; several failures in a row end the
pass. Every write is checked by a targeted scan: the song keeps its ID and its album, and
each artist is listed; otherwise the file is put back.

Confirmed splits (owner, 2026-12-06): an album held because no source confirmed the
separate artists of its text (``CONFIRMABLE``) is offered to an administrator on the
dashboard with ``names.split``'s proposal (``proposals``). Confirmed (``confirm``), it is
listed as the album pass lists any album, with the source "owner"; later passes keep that
list (an album record of that source is planned with its names, never asked of the
catalogs again: a song added since gets it too), and turning the setting off takes it back
like any other.

Turned off, a pass takes back what Shijhon wrote, for files still as it left them; a file
changed since is left alone, also when the setting is on again.

With ``SHIJHON_ARTIST_LISTS_REPORT=1`` in Shijhon's environment, passes only report: what
they would write, by source, and why other songs are left (one log line a pass); nothing
is written or recorded, and imports are published as they are.
"""

from __future__ import annotations

import json
import logging
import os
import time
import unicodedata
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anyio

from shijhon.artist_lists.files import Entry, LibraryFiles, ListError, Made, file_digest
from shijhon.artist_lists.names import listed, maybe_joined, split
from shijhon.artist_lists.sources import (
    Resolution,
    Skips,
    Sources,
    Subject,
    Unavailable,
    song_subject,
)
from shijhon.catalog.base import CatalogError
from shijhon.locks import Pause, fenced
from shijhon.matching.normalize import fold
from shijhon.music_imports.lists import ImportLists
from shijhon.navidrome.client import NavidromeError, NavidromeService
from shijhon.placeholders import tags as tagging
from shijhon.placeholders.engine import (
    IN_USE_SECONDS,
    MaterializeError,
    PlaceholderEngine,
    ReplaceError,
)
from shijhon.store import Store

log = logging.getLogger(__name__)

FIRST_PASS_SECONDS = 600.0  # after a start: the start's own passes go first
PASS_SECONDS = 6 * 3600.0
PAUSE_SECONDS = 1.0  # between two songs asked about
UNRESOLVED_SECONDS = 30 * 86400.0  # no list, or differing ones: asked again after
SKIPPED_SECONDS = 7 * 86400.0  # a file that could not take one: looked at again after
FAILED_SECONDS = 86400.0  # a catalog that failed, a write put back: tried again after
FAILURES_IN_A_ROW = 3  # end a pass: a catalog or Navidrome is down
PUBLISH_SECONDS = 20.0  # an imported file's list at its publication, at most
CHUNK = 400  # keys looked up in one query (well under SQLite's limit of variables)
REPORT = "SHIJHON_ARTIST_LISTS_REPORT"
OWNER = "owner"  # the source of an album list an administrator confirmed
# Why an album got no list that an administrator may confirm a split for: no source
# confirmed the separate artists of its text, or the sources disagree (not a catalog that
# failed, songs that cannot take a list that was found, nor a song whose own album artists
# list differs: ``OWN_LIST_DIFFERS``).
CONFIRMABLE = frozenset(
    {"no_list", "one_artist", "release_partial", "release_differs", "lists_differ"}
)
OWN_LIST_DIFFERS = "own_list_differs"  # a song's file lists other album artists already
NOT_ALLOWED = "not_allowed"  # a music folder file while ``artist_lists_library`` is off
NOT_ARTISTS = frozenset(fold(n) for n in ("[Unknown Artist]", "Various Artists"))
# Skips that a file keeps (looked at again only after a while).
_LASTING = frozenset({"format", "listed", "identified", "other_tags", "identity", "link",
                      "hard_link", "other_mount", "read_only", "owner", "outside",
                      "edited"})  # fmt: skip


def report_only() -> bool:
    return os.environ.get(REPORT, "").strip().lower() not in ("", "0", "false", "no")


def _artists(song: Mapping[str, Any] | None, role: str = "artist") -> list[str]:
    people = (song or {}).get("participants") or {}
    return [str(p.get("name") or "") for p in people.get(role) or [] if isinstance(p, dict)]


def _cased(names: Sequence[str]) -> list[str]:
    """Names as Navidrome tells artists apart: letter case aside (its index keeps the first
    spelling it read: "Kamaara, Grim Salvo" for a file's "KAMAARA, Grim Salvo")."""
    return [unicodedata.normalize("NFKC", n).casefold() for n in names]


def _failure(exc: BaseException) -> str:
    """The reason a catalog failure is recorded with: who failed and how."""
    if isinstance(exc, Unavailable) and exc.failed:
        return ("catalog: " + "; ".join(exc.failed))[:200]
    if isinstance(exc, CatalogError):
        return f"catalog: {exc.kind} {exc.reason}"[:200]
    return "catalog"


@dataclass
class Candidate:
    song: dict[str, Any]
    subject: Subject
    kind: str  # "file" or "import"
    key: str
    relative: str
    album_id: str
    album_artist: str
    resolution: Resolution | None = None
    skip: str | None = None
    gated: bool = False  # (a report: a music folder file, its setting off)
    row: Any = None  # its record when the pass began


@dataclass
class AlbumCandidate:
    """An album Navidrome credits to one album artist whose name may join several."""

    album_id: str
    artist: str  # the album artist text its files show
    title: str


@dataclass
class Member:
    """A song of such an album without the album's list yet."""

    song: dict[str, Any]
    kind: str  # "file", "import" or "placeholder" (silent or delivered audio)
    key: str  # its song ID
    relative: str
    row: Any = None  # its ``artist_lists`` row (a file's: made before it is written)


@dataclass
class AlbumPlan:
    names: tuple[str, ...] = ()
    source: str = ""
    members: list[Member] = field(default_factory=list)  # songs without the list yet
    waiting: Counter[str] = field(default_factory=Counter)  # songs that cannot take it now
    gated: int = 0  # music folder files while ``artist_lists_library`` is off
    held: str = ""  # why nothing is written
    retry: float = UNRESOLVED_SECONDS
    vetoed_by: tuple[str, ...] = ()
    evidence: list[str] = field(default_factory=list)  # the releases it was decided by
    tag: list[str] = field(default_factory=list)  # the recorded ones (their album tags)


@dataclass(frozen=True)
class Proposal:
    """An album an administrator may give the list ``names.split`` proposes."""

    album_id: str
    artist: str  # its album artist text
    names: tuple[str, ...]
    reason: str  # why the pass holds it (``CONFIRMABLE``)


@dataclass(frozen=True)
class Confirmed:
    """What an administrator's confirmed split did: "written" (every song has the list),
    "held" or "failed" with a reason (the songs that could take it have it; a later pass
    finishes the album), or "stale": the album is not offered as it was (nothing written).
    """

    state: str
    reason: str = ""
    names: tuple[str, ...] = ()
    title: str = ""
    given: int = 0  # songs given the list now


@dataclass
class Summary:
    looked: int = 0
    written: Counter[str] = field(default_factory=Counter)  # by source
    albums: int = 0
    unresolved: int = 0
    ambiguous: int = 0
    skipped: Counter[str] = field(default_factory=Counter)
    failed: Counter[str] = field(default_factory=Counter)
    undone: int = 0
    declined: int = 0
    held: Counter[str] = field(default_factory=Counter)  # why no list: one_artist, ...
    addons_skipped: int = 0  # add-ons asked no more in the pass (they kept failing)
    vetoes: Counter[str] = field(default_factory=Counter)  # one-artist answers, by who gave them
    gated: Counter[str] = field(default_factory=Counter)  # (a report) music folder files, by source
    # The album pass: albums looked at, listed (by source), held and failed (by reason).
    albums_looked: int = 0
    album_sources: Counter[str] = field(default_factory=Counter)
    album_held: Counter[str] = field(default_factory=Counter)
    album_failed: Counter[str] = field(default_factory=Counter)
    albums_gated: Counter[str] = field(default_factory=Counter)  # (a report)
    listed_albums: set[str] = field(default_factory=set)  # (a report) by the songs' pass

    def line(self, report: bool) -> str:
        def each(counts: Counter[str]) -> str:
            return ", ".join(f"{k} {v}" for k, v in sorted(counts.items()) if v) or "none"

        given = sum(self.written.values())
        verb = "at most would be given" if report else "given"
        return (
            f"artist lists{' (report only)' if report else ''}: {self.looked} song(s) with"
            f" joined artists looked at; {given} {verb} their list (by source:"
            f" {each(self.written)}); {self.albums} album(s) also listed under each artist"
            f" (by the album's source: {each(self.album_sources)}; of {self.albums_looked}"
            f" album(s) looked at; held: {each(self.album_held)}; failed:"
            f" {each(self.album_failed)});"
            f" {self.unresolved} without a list, {self.ambiguous} ambiguous (by reason:"
            f" {each(self.held)}); skipped: {each(self.skipped)}; failed: {each(self.failed)};"
            f" add-ons skipped for the pass: {self.addons_skipped}; one artist named with the"
            f" whole text, by source: {each(self.vetoes)}"
            + (
                f"; {sum(self.gated.values())} more would be given with the music folder"
                f" setting on (by source: {each(self.gated)})"
                if self.gated
                else ""
            )
            + (
                f"; {sum(self.albums_gated.values())} more album(s) would be listed with the"
                f" music folder setting on (by source: {each(self.albums_gated)})"
                if self.albums_gated
                else ""
            )
        )


class ArtistLists:
    def __init__(
        self,
        navidrome: NavidromeService,
        store: Store,
        sources: Sources,
        files: LibraryFiles,
        *,
        placeholder_folder: str,
        imports: ImportLists | None = None,
        engine: PlaceholderEngine | None = None,
        enabled: bool = True,
        library: bool = False,
        report: bool | None = None,
        stopping: Callable[[], bool] = lambda: False,
        clock: Callable[[], float] = time.time,
        pause: float | None = None,
    ) -> None:
        self.navidrome = navidrome
        self.store = store
        self.sources = sources
        self.files = files
        self.placeholders = placeholder_folder.strip("/") + "/"
        self.imports = imports
        self.engine = engine  # (placeholders of an album the album pass lists)
        self.report = report_only() if report is None else report
        self.stopping = stopping
        self.clock = clock
        self.pause = PAUSE_SECONDS if pause is None else pause
        self._enabled = enabled
        self._library = library
        self._last_line = ""  # (the last pass's summary: an unchanged one is not logged)
        self._blocked = 0  # (music folder files Shijhon could not write, as last counted)
        self._wake = anyio.Event()
        # One writer at a time: the recovery of what a stop left, an undo, each album a pass
        # plans and writes, and an administrator's confirm (none takes another's work under
        # way for one a stop interrupted, nor writes from receipts read before another's).
        self._writes = anyio.Lock()
        # Library writes pause for a backup's moment (``locks.Pause``; set by the app).
        self.fence: Pause | None = None
        # (Tests: awaited at the album pass's steps, as ``LibraryFiles.step``.)
        self.step: Callable[[str], Awaitable[None]] | None = None
        if imports is not None:
            imports.publish_names = self.publish_names

    @property
    def enabled(self) -> bool:
        return self._enabled

    @enabled.setter
    def enabled(self, value: bool) -> None:
        """The dashboard's setting, applied at once: a pass follows."""
        if value != self._enabled:
            self._enabled = value
            self._wake.set()

    @property
    def library(self) -> bool:
        return self._library

    @library.setter
    def library(self, value: bool) -> None:
        """The music folder's files too (``[catalog] artist_lists_library``), applied at
        once: a pass follows (off gives those Shijhon changed back)."""
        if value != self._library:
            self._library = value
            self._wake.set()

    def read_only(self) -> bool:
        """Whether files of the music folder are to be listed but Shijhon cannot write the
        folder, or the last pass found files it cannot write (read-only for it, or another
        user's): Diagnostics says so."""
        if not (self._enabled and self._library):
            return False
        return self._blocked > 0 or not os.access(self.files.root, os.W_OK | os.X_OK)

    def lookups(self) -> bool:
        """Whether the credit repair may ask the add-on catalogs and write their lists
        now: while the setting is on and passes do more than report."""
        return self._enabled and not self.report

    async def run(self) -> None:
        try:  # (what a stop left goes first, not with the first pass; also when reporting)
            await self.recover()
        except Exception as exc:
            log.warning("artist lists: what a stop left is put right later: %s", exc)
        with anyio.move_on_after(FIRST_PASS_SECONDS):
            await self._wake.wait()
        while True:
            self._wake = anyio.Event()
            try:
                await self.once()
            except (NavidromeError, CatalogError) as exc:
                log.info("artist lists: pass ended early: %s", exc)
            except Exception:  # (the next pass goes on)
                log.exception("artist lists: pass failed")
            if self.report:
                await self._wake.wait()  # (one report a start; another when the setting changes)
            else:
                with anyio.move_on_after(PASS_SECONDS):
                    await self._wake.wait()

    async def recover(self) -> None:
        """What a stop left: a write or undo of a file or of an import not finished."""
        async with self._writes, fenced(self.fence):
            await self._recover()

    async def _recover(self) -> None:
        if await self.files.recover():
            log.info("artist lists: a write a stop interrupted was put right")
        if self.imports is not None and await self.imports.recover():
            log.info("artist lists: an imported file's change a stop interrupted was put right")

    async def once(self) -> Summary:
        """One pass (module docstring); returns what it did."""
        summary = Summary()
        await self.recover()  # (an earlier write a stop left: not a new one)
        if self.report:
            await self._pass(summary)
            log.info(summary.line(True))
            return summary
        if self._enabled:  # (off: kept, they name the lists fills may have copied)
            await self.store.execute(
                "DELETE FROM artist_lists WHERE state = 'undone' AND phase = '' AND discard IS NULL"
            )  # (one with copies left to delete: its imports' recovery deletes them first)
        if not self._enabled or not self._library:
            # Off: everything Shijhon wrote goes back; the music folder's files alone off:
            # those (imports and placeholders keep following the first setting).
            kinds = ("file",) if self._enabled else ("file", "import")
            await self._undo_all(summary, kinds)
            if not self._enabled:
                async with self._writes:
                    await self._undo_albums(summary)
            if summary.undone or summary.declined:
                log.info(
                    "artist lists: turned off%s; %d file(s) given back as they were, %d"
                    " changed since and left alone",
                    " for the music folder" if self._enabled else "",
                    summary.undone,
                    summary.declined,
                )
        if not self._enabled:
            return summary
        if self._library:  # (albums held for music folder files: due at once)
            await self.store.execute(
                "UPDATE album_artist_lists SET retry_at = NULL WHERE reason = ?", [NOT_ALLOWED]
            )
        await self._pass(summary)
        # (From the outcomes kept: such a skip is looked at again only after a while, so
        # the pass's own count would forget it at the next pass.)
        blocked = await self.store.fetchone(
            "SELECT COUNT(*) AS n FROM artist_lists WHERE kind = 'file' AND state = 'skipped'"
            " AND reason IN ('read_only', 'owner')"
        )
        self._blocked = int(blocked["n"]) if blocked is not None else 0
        if summary.looked or summary.albums_looked:
            line = summary.line(False)
            if line != self._last_line:  # (passes that change nothing say it once)
                log.info(line)
                self._last_line = line
        return summary

    # --- the candidates ------------------------------------------------------------

    async def candidates(self) -> list[Candidate]:
        """The songs Navidrome credits to one artist whose name may join several: library
        files and imports' published files (not Shijhon's placeholders)."""
        return (await self._candidates())[0]

    async def _candidates(self) -> tuple[list[Candidate], list[AlbumCandidate]]:
        """``candidates``, and the albums Navidrome credits to one album artist whose name
        may join several (the album pass's). Names compare as Navidrome's index does,
        letter case aside (``_cased``)."""
        found: dict[str, Candidate] = {}
        albums: dict[str, AlbumCandidate] = {}
        for artist in await self.navidrome.artists():
            name = str(artist.get("name") or "")
            if not maybe_joined(name) or fold(name) in NOT_ARTISTS:
                continue
            if self.stopping():
                break
            for song in await self.navidrome.every_artist_song(str(artist["id"])):
                ident, relative = str(song.get("id") or ""), str(song.get("path") or "")
                if not ident or song.get("missing"):
                    continue
                album_id = str(song.get("albumId") or "")
                shown = str(song.get("albumArtist") or "")
                if (
                    album_id
                    and album_id not in albums
                    and _cased([shown]) == _cased([name])
                    and _cased(_artists(song, "albumartist")) == _cased([name])
                ):
                    albums[album_id] = AlbumCandidate(album_id, shown, str(song.get("album") or ""))
                if (
                    ident in found
                    or _cased([str(song.get("artist") or "")]) != _cased([name])
                    or _cased(_artists(song)) != _cased([name])
                    or relative.startswith(self.placeholders)
                ):
                    continue
                kind = (
                    "import"
                    if self.imports is not None
                    and relative.startswith(self.imports.imports.storage.folder + "/")
                    else "file"
                )
                found[ident] = Candidate(
                    song,
                    song_subject(song),
                    kind,
                    ident,
                    relative,
                    album_id,
                    shown,
                )
        return list(found.values()), list(albums.values())

    async def _records(self, keys: Sequence[str] | None = None) -> dict[str, Any]:
        """Each row by its key, and by "song:" and its song ID; only the rows of the songs
        ``keys`` (by key or song ID), when given."""
        if keys is None:
            rows = list(await self.store.fetchall("SELECT * FROM artist_lists"))
        else:
            rows = []
            for start in range(0, len(keys), CHUNK):
                chunk = list(keys[start : start + CHUNK])
                marks = ",".join("?" * len(chunk))
                rows += await self.store.fetchall(
                    f"SELECT * FROM artist_lists WHERE key IN ({marks})"  # noqa: S608
                    f" OR song_id IN ({marks}) ORDER BY rowid",
                    [*chunk, *chunk],
                )
        out: dict[str, Any] = {}
        for row in rows:
            out[str(row["key"])] = row
            if row["song_id"]:
                out.setdefault("song:" + str(row["song_id"]), row)
        return out

    def _due(self, candidate: Candidate, records: Mapping[str, Any]) -> bool:
        found = [r for r in (records.get(candidate.key), records.get("song:" + candidate.key)) if r]
        if any(r["state"] in ("written", "declined", "undone") or r["phase"] for r in found):
            return False
        record = records.get(candidate.key)
        if record is None:
            return True
        if record["artist"] != candidate.subject.artist or record["path"] != candidate.relative:
            return True
        return float(record["retry_at"] or 0) <= self.clock()

    # --- a pass --------------------------------------------------------------------

    async def _pass(self, summary: Summary) -> None:
        skips = Skips()
        try:
            songs, albums = await self._candidates()
            if await self._songs(summary, skips, songs):
                await self._albums(summary, skips, albums)
        finally:
            summary.addons_skipped = len(skips.addons)

    async def _songs(self, summary: Summary, skips: Skips, candidates: list[Candidate]) -> bool:
        """The songs' own lists; returns whether the pass goes on (not stopped, the
        catalogs not failing)."""
        records = await self._records()
        albums: dict[str, list[Candidate]] = {}
        for candidate in candidates:
            candidate.row = records.get(candidate.key)
            albums.setdefault(candidate.album_id or candidate.key, []).append(candidate)
        failures = 0
        asked = 0
        for album_id, members in albums.items():
            if self.stopping() or (not self._enabled and not self.report):
                return False
            due = [c for c in members if self._due(c, records)]
            if not due:
                continue
            for candidate in due:
                if self.stopping():
                    return False
                summary.looked += 1
                candidate.skip = await self._skip(candidate)
                if candidate.skip == NOT_ALLOWED:
                    summary.skipped[NOT_ALLOWED] += 1  # (counted, not recorded: on, it is due)
                    continue
                if candidate.skip is not None:
                    summary.skipped[candidate.skip] += 1
                    await self._note(
                        candidate,
                        "skipped",
                        reason=candidate.skip,
                        retry=SKIPPED_SECONDS if candidate.skip in _LASTING else FAILED_SECONDS,
                    )
                    continue
                if asked:
                    await anyio.sleep(self.pause)
                asked += 1
                try:
                    candidate.resolution = await self.sources.resolve(
                        candidate.subject, skips=skips
                    )
                    failures = 0
                except (Unavailable, CatalogError) as exc:
                    summary.failed["catalog"] += 1
                    await self._note(
                        candidate, "failed", reason=_failure(exc), retry=FAILED_SECONDS
                    )
                    if isinstance(exc, Unavailable) and exc.answered:
                        continue  # (one add-on down: the others answered, the pass goes on)
                    failures += 1
                    if failures >= FAILURES_IN_A_ROW:
                        log.info("artist lists: catalogs failed %d times in a row (%s); the"
                                 " next pass goes on", failures, exc)  # fmt: skip
                        return False
                    continue
                if candidate.resolution.state != "resolved":
                    if candidate.resolution.state == "ambiguous":
                        summary.ambiguous += 1
                    else:
                        summary.unresolved += 1
                    summary.held[candidate.resolution.source or "no_list"] += 1
                    summary.vetoes.update(candidate.resolution.vetoed_by)
                    await self._note(
                        candidate,
                        candidate.resolution.state,
                        reason=candidate.resolution.source,
                        retry=UNRESOLVED_SECONDS,
                    )
            resolved = [c for c in due if c.resolution and c.resolution.state == "resolved"]
            if resolved:
                async with self._writes:
                    resolved = await self._still_due(resolved)
                    if resolved:
                        album_names = await self._album_list(album_id, members, resolved, skips)
                        await self._write_album(resolved, album_names, summary)
        return True

    async def _still_due(self, resolved: Sequence[Candidate]) -> list[Candidate]:
        """Under the writer's lock, right before their write: the songs still due, each
        with its receipt as it is now (an administrator's confirm may have given its file
        the album's list since the pass read it; that write's receipt is kept with this
        one's), and Navidrome's song as it is now."""
        records = await self._records([c.key for c in resolved])
        due = []
        for candidate in resolved:
            if not self._due(candidate, records):
                continue
            candidate.row = records.get(candidate.key)
            if candidate.row is not None and candidate.row["album_state"] == "written":
                song = await self.navidrome.song(candidate.key)
                if song is None or str(song.get("path") or "") != candidate.relative:
                    continue  # (moved or gone since: a later pass looks at it again)
                candidate.song = song
            due.append(candidate)
        return due

    async def _skip(self, candidate: Candidate) -> str | None:
        if candidate.kind == "file" and not self._library:
            if not self.report:
                return NOT_ALLOWED
            # A report tells what the music folder's setting would do too (writing nothing).
            candidate.gated = True
        if candidate.kind == "import":
            assert self.imports is not None
            item = await self.imports.item_of(candidate.key)
            return None if item is not None else "import_busy"
        return await anyio.to_thread.run_sync(self.files.skip, candidate.relative)

    async def _album_list(
        self,
        album_id: str,
        members: Sequence[Candidate],
        resolved: Sequence[Candidate],
        skips: Skips,
    ) -> list[str] | None:
        """The album artists list: when every song of the album gets the same list now and
        the album's artist text is exactly those names - or the album's other songs have
        it already, written with this list and album artists list (an album a hard stop
        or a failed commit left part listed is finished, not left split). Not when the
        album's own release says otherwise or cannot be asked now (the album pass decides
        that album)."""
        if not album_id or album_id == resolved[0].key:
            return None
        decided = await self.store.fetchone(
            "SELECT source FROM album_artist_lists WHERE album_id = ?", [album_id]
        )
        if decided is not None and decided["source"] == OWNER:
            return None  # (an administrator's list: the album pass gives it)
        names = {c.resolution.names for c in resolved if c.resolution}
        if len(names) != 1 or len(resolved) != len(members):
            return None
        shown = {c.album_artist for c in members}
        if len(shown) != 1:
            return None
        try:
            songs = await self.navidrome.songs_of_album(album_id)
        except NavidromeError:
            return None
        album = listed(shown.pop(), next(iter(names)))
        if album is None:
            return None
        written = await self.store.fetchall(
            "SELECT key, song_id, artists, album_artists FROM artist_lists"
            " WHERE album_id = ? AND state = 'written' AND kind IN ('file', 'import')",
            [album_id],
        )
        listed_before = {
            str(r["song_id"] or r["key"])
            for r in written
            if json.loads(r["artists"] or "null") == list(next(iter(names)))
            and json.loads(r["album_artists"] or "null") == album
        }
        present = {str(s.get("id")) for s in songs if not s.get("missing")}
        if present != {c.key for c in members} | (listed_before & present):
            return None
        title = next((str(s.get("album") or "") for s in songs), "")
        try:
            evidence = await self.sources.album_releases(album_id, skips)
            if evidence.missing:
                return None
            release = (
                await self.sources.album(
                    resolved[0].album_artist,
                    title,
                    evidence.releases,
                    skips,
                    _track_list(s for s in songs if not s.get("missing")),
                )
                if evidence.releases
                else Resolution("unresolved")
            )
        except (Unavailable, CatalogError):
            return None
        if release.state == "ambiguous" or (
            release.state == "resolved" and list(release.names) != album
        ):
            return None
        return album

    async def _write_album(
        self, resolved: Sequence[Candidate], album_names: list[str] | None, summary: Summary
    ) -> None:
        """An album's files given their lists together: before one scan, all of them or -
        with the album artists list - none (those written go back). Files, the scan and
        the records span both databases: never while a backup notes the stores."""
        async with fenced(self.fence):
            await self._write_album_fenced(resolved, album_names, summary)

    async def _write_album_fenced(
        self, resolved: Sequence[Candidate], album_names: list[str] | None, summary: Summary
    ) -> None:
        if self.stopping():
            return
        if self.report:
            for candidate in resolved:
                assert candidate.resolution is not None
                counted = summary.gated if candidate.gated else summary.written
                counted[candidate.resolution.source] += 1
            if album_names and resolved[0].album_id not in summary.listed_albums:
                # (Counted here, not again by the album pass: as listed, or as one the music
                # folder's setting would list when its files are not allowed now.)
                if any(c.gated for c in resolved):
                    summary.albums_gated["songs"] += 1
                else:
                    summary.albums += 1
                summary.listed_albums.add(resolved[0].album_id)
            return
        outcomes: dict[str, Made | ListError] = {}
        files = [c for c in resolved if c.kind == "file"]
        imported = [c for c in resolved if c.kind == "import"]
        if files:
            for candidate in files:
                await self._note(candidate, "failed", reason="interrupted", retry=FAILED_SECONDS)
            outcomes |= await self.files.write_many([self._entry(c, album_names) for c in files])
        if imported:
            assert self.imports is not None
            outcomes |= await self.imports.write_many(
                [self._import_entry(c, album_names) for c in imported]
            )
        failed = [c for c in resolved if isinstance(outcomes.get(c.key), ListError)]
        written = [c for c in resolved if isinstance(outcomes.get(c.key), Made)]
        for candidate in failed:
            error = outcomes[candidate.key]
            assert isinstance(error, ListError)
            lasting = error.reason in _LASTING
            (summary.skipped if lasting else summary.failed)[error.reason] += 1
            await self._note(
                candidate,
                "skipped" if lasting else "failed",
                reason=error.reason,
                retry=SKIPPED_SECONDS if lasting else FAILED_SECONDS,
            )
        # (A failed file leaves the others as they are written: the album pass, or a later
        # pass, gives the album's list to the songs that lack it.)
        for candidate in written:
            assert candidate.resolution is not None
            summary.written[candidate.resolution.source] += 1
        if album_names and written and not failed:
            summary.albums += 1

    def _request(self, candidate: Candidate, album_names: list[str] | None) -> dict[str, Any]:
        assert candidate.resolution is not None
        values: dict[str, list[str]] = {"artists": list(candidate.resolution.names)}
        if album := _adding(candidate, album_names):
            values["albumartists"] = album
        return {"values": values, "pin": True, "artist": candidate.subject.artist}

    def _import_entry(
        self, candidate: Candidate, album_names: list[str] | None
    ) -> tuple[str, dict[str, Any], Any, dict[str, Any]]:
        assert candidate.resolution is not None
        names = list(candidate.resolution.names)
        record = {
            "artist": candidate.subject.artist,
            "source": candidate.resolution.source,
            "artists": names,
            "album_artists": _adding(candidate, album_names),
            "album_id": candidate.album_id,
        }
        return (
            candidate.key,
            self._request(candidate, album_names),
            self._settled(candidate, names, album_names),
            record,
        )

    def _entry(self, candidate: Candidate, album_names: list[str] | None) -> Entry:
        assert candidate.resolution is not None
        names = list(candidate.resolution.names)
        source = candidate.resolution.source

        # (A file the album pass gave its album's list before: one record of both - unless
        # the file changed since, ``_kept``: then this write's alone.)
        row = candidate.row

        adding = _adding(candidate, album_names)

        def commit(made: Made) -> tuple[str, list[Any]]:
            kept = _kept(row, made)
            previous: dict[str, None] = json.loads(row["previous"] or "{}") if kept else {}
            previous["artists"] = None
            if adding:
                previous["albumartists"] = None
            if made.pinned:
                previous["albumartist"] = None
            before = (
                (row["size_before"], row["sha_before"], row["raw_before"])
                if kept
                else (made.size_before, made.sha_before, made.raw_before)
            )
            album_list = json.dumps(adding) if adding else row["album_artists"] if kept else None
            return (
                "UPDATE artist_lists SET state = 'written', reason = '', source = ?,"
                " artists = ?, album_artists = ?, album_state = ?, previous = ?,"
                " album_id = ?, size_before = ?, sha_before = ?, raw_before = ?,"
                " size_after = ?, sha_after = ?, phase = 'drop', updated_at = ?,"
                " retry_at = NULL WHERE key = ?",
                [
                    source,
                    json.dumps(names),
                    album_list,
                    row["album_state"] if kept else "",
                    json.dumps(previous),
                    candidate.album_id,
                    *before,
                    made.size,
                    made.sha256,
                    self.clock(),
                    candidate.key,
                ],
            )

        return Entry(
            candidate.key,
            candidate.relative,
            self._request(candidate, album_names),
            self._settled(candidate, names, album_names),
            commit,
            check=self._allowed,
        )

    def _allowed(self, made: Made) -> None:
        """Right before a music folder file's swap: still allowed (either setting may have
        been turned off since the pass planned the write)."""
        if not (self._enabled and self._library):
            raise ListError(NOT_ALLOWED)

    def _settled(
        self, candidate: Candidate, names: list[str], album_names: list[str] | None
    ) -> Callable[[dict[str, Any] | None, int], bool]:
        def settled(song: dict[str, Any] | None, size: int) -> bool:
            return (
                song is not None
                and not song.get("missing")
                and song.get("path") == candidate.relative
                and song.get("size") == size
                and str(song.get("albumId") or "") == candidate.album_id
                and str(song.get("albumArtist") or "") == candidate.album_artist
                and _cased(_artists(song)) == _cased(names)
                and (
                    not album_names or _cased(_artists(song, "albumartist")) == _cased(album_names)
                )
            )

        return settled

    async def _note(
        self,
        candidate: Candidate,
        state: str,
        *,
        reason: str = "",
        retry: float | None = None,
    ) -> None:
        if self.report:
            return
        resolution = candidate.resolution
        await self.store.execute(
            "INSERT INTO artist_lists (key, song_id, kind, path, item_id, artist, state, reason,"
            " source, artists, album_id, updated_at, retry_at) VALUES"
            " (?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (key) DO UPDATE SET"
            " song_id = excluded.song_id, path = excluded.path, artist = excluded.artist,"
            " state = excluded.state, reason = excluded.reason, source = excluded.source,"
            " artists = excluded.artists, album_id = excluded.album_id,"
            " updated_at = excluded.updated_at, retry_at = excluded.retry_at"
            " WHERE artist_lists.phase = '' AND artist_lists.state <> 'written'",
            [
                candidate.key,
                candidate.key,
                candidate.kind,
                candidate.relative,
                candidate.subject.artist,
                state,
                reason,
                resolution.source if resolution else "",
                json.dumps(list(resolution.names)) if resolution and resolution.names else None,
                candidate.album_id,
                self.clock(),
                self.clock() + retry if retry is not None else None,
            ],
        )

    # --- taking it back ------------------------------------------------------------

    async def _undo_all(self, summary: Summary, kinds: tuple[str, ...]) -> None:
        marks = ",".join("?" * len(kinds))
        rows = await self.store.fetchall(
            "SELECT * FROM artist_lists"  # noqa: S608
            " WHERE (state = 'written' OR album_state = 'written')"
            f" AND kind IN ({marks}) AND phase = ''"
            # (An album list alone: ``retry_at`` is the song's own question's.)
            " AND (retry_at IS NULL OR retry_at <= ? OR state <> 'written')"
            " ORDER BY album_id, key",
            [*kinds, self.clock()],
        )
        albums: dict[tuple[str, str], list[Any]] = {}
        for row in rows:
            albums.setdefault((str(row["album_id"] or row["key"]), row["kind"]), []).append(row)
        for index, planned in enumerate(albums.values()):
            if index:
                await anyio.sleep(self.pause)
            async with self._writes:
                off = not self._enabled if "import" in kinds else not self._library
                if self.stopping() or not off:
                    return  # (on again meanwhile)
                # (Read again under the writer's lock: a write since gave a row new receipts.)
                group = await self._fresh(planned, kinds)
                undone = await self._undo_many(group) if group else {}
            for key, outcome in undone.items():
                if outcome == "":
                    summary.undone += 1
                elif outcome == "declined":
                    summary.declined += 1
                else:
                    log.info("artist lists: %s not given back now: %s", key, outcome)
                    summary.failed[str(outcome)] += 1
                    # (asked again a while later, not every pass: a folder read-only again;
                    # a removed import's file, only after a week: it may stay removed)
                    wait = SKIPPED_SECONDS if outcome == "import_removed" else FAILED_SECONDS
                    await self.store.execute(
                        "UPDATE artist_lists SET retry_at = ? WHERE key = ?"
                        " AND (state = 'written' OR album_state = 'written')",
                        [self.clock() + wait, key],
                    )

    async def _fresh(self, rows: Sequence[Any], kinds: tuple[str, ...]) -> list[Any]:
        """Rows of ``_undo_all``'s as they are now, those still to take back."""
        keys = [str(r["key"]) for r in rows]
        marks, kind_marks = ",".join("?" * len(keys)), ",".join("?" * len(kinds))
        return list(
            await self.store.fetchall(
                "SELECT * FROM artist_lists"  # noqa: S608
                f" WHERE key IN ({marks}) AND kind IN ({kind_marks})"
                " AND (state = 'written' OR album_state = 'written') AND phase = ''"
                " ORDER BY key",
                [*keys, *kinds],
            )
        )

    def _undone(self, row: Any) -> Callable[[dict[str, Any] | None, int], bool]:
        """Whether Navidrome shows a file's lists taken back: its own list (the joined
        artist again), its album's (one album artist again)."""
        artist, album_id = str(row["artist"]), str(row["album_id"] or "")
        own = row["state"] == "written"
        album = row["album_state"] == "written" or bool(row["album_artists"])
        # (Its pinned album artist taken out too: Navidrome takes the album's artists from
        # the song's credit again, a guest's included.)
        unpinned = "albumartist" in json.loads(row["previous"] or "{}")

        def settled(song: dict[str, Any] | None, size: int) -> bool:
            people = _artists(song, "albumartist")
            return (
                song is not None
                and not song.get("missing")
                and song.get("size") == size
                and (not album_id or str(song.get("albumId") or "") == album_id)
                and (not own or _cased(_artists(song)) == _cased([artist]))
                and (
                    not album
                    or (_cased(people) == _cased(_artists(song)) if unpinned else len(people) == 1)
                )
            )

        return settled

    async def _undo_many(self, rows: Sequence[Any]) -> dict[str, str]:
        """Take files' lists back, a few at once (one album's): each row's outcome is ""
        when done, "declined" when its file changed since or is gone (left alone for good),
        else why not now (tried again later)."""
        async with fenced(self.fence):
            return await self._undo_many_fenced(rows)

    async def _undo_many_fenced(self, rows: Sequence[Any]) -> dict[str, str]:
        outcomes: dict[str, str] = {}
        imported = [r for r in rows if r["kind"] == "import"]
        if imported:
            if self.imports is None:
                outcomes |= {str(r["key"]): "import_busy" for r in imported}
            else:
                done = await self.imports.undo_many([(r, self._undone(r)) for r in imported])
                for row in imported:
                    outcome = done[str(row["key"])]
                    if outcome in ("declined", "gone"):
                        await self._decline(row, str(outcome))
                        outcome = "declined"
                    outcomes[str(row["key"])] = (
                        outcome.reason if isinstance(outcome, ListError) else str(outcome)
                    )
        entries: list[Entry] = []
        for row in (r for r in rows if r["kind"] == "file"):
            why = await self._undoable(row)
            if why:
                outcomes[str(row["key"])] = why
                continue
            entries.append(self._undo_entry(row))
        if entries:
            for key, given in (await self.files.write_many(entries)).items():
                outcomes[key] = given.reason if isinstance(given, ListError) else ""
        return outcomes

    async def _undoable(self, row: Any) -> str:
        """Why a library file's list is not taken back now ("": it is): "declined" when
        the file changed since or is confirmed gone; another reason when that cannot be
        told now (the library unreachable or not mounted, an error): asked again later."""
        relative = str(row["path"])
        try:
            path = self.files.absolute(relative)
        except ListError as exc:
            return exc.reason
        try:
            info = await anyio.to_thread.run_sync(os.lstat, path)
            current = await anyio.to_thread.run_sync(file_digest, path)
        except FileNotFoundError:
            if await anyio.to_thread.run_sync(self.files.there, path):
                await self._decline(row, "gone")
                return "declined"
            return "library_missing"
        except ListError as exc:
            return exc.reason
        except OSError as exc:
            return type(exc).__name__
        if info.st_nlink != 1 or current != (row["size_after"], row["sha_after"]):
            await self._decline(row, "changed")
            return "declined"
        return ""

    def _undo_entry(self, row: Any) -> Entry:
        relative = str(row["path"])
        previous = json.loads(row["previous"] or "{}")
        settled = self._undone(row)

        def check(made: Made) -> None:
            # The file the undo copied is still as Shijhon left it (an edit after
            # ``_undoable`` looked: left alone; the swap then goes ahead only on this file).
            if (made.size_before, made.sha_before) != (row["size_after"], row["sha_after"]):
                raise ListError("changed")
            if made.raw_after != row["raw_before"]:
                raise ListError("not_restorable")

        def commit(made: Made) -> tuple[str, list[Any]]:
            return (
                "UPDATE artist_lists SET state = CASE WHEN state = 'declined' THEN state"
                " ELSE 'undone' END, album_state = '', phase = 'drop', updated_at = ?"
                " WHERE key = ?",
                [self.clock(), row["key"]],
            )

        return Entry(
            str(row["key"]),
            relative,
            {"values": dict.fromkeys(previous), "artist": None},
            lambda song, size: settled(song, size) and (song or {}).get("path") == relative,
            commit,
            "undo",
            check,
        )

    async def _decline(self, row: Any, reason: str) -> None:
        await self.store.execute(
            "UPDATE artist_lists SET state = 'declined', album_state = '', reason = ?,"
            " updated_at = ? WHERE key = ? AND phase = ''",
            [reason, self.clock(), row["key"]],
        )

    # --- albums --------------------------------------------------------------------

    async def _album_records(self) -> dict[str, Any]:
        rows = await self.store.fetchall("SELECT * FROM album_artist_lists")
        return {str(r["album_id"]): r for r in rows}

    def _album_due(self, album: AlbumCandidate, record: Any, refs: list[str]) -> bool:
        if record is None or record["artist"] != album.artist:
            return True
        if json.loads(record["evidence"] or "[]") != refs:
            return True  # (its releases changed since: what held it may no longer)
        if record["state"] == "written":
            return True  # (a candidate still: a song of it came without the list since)
        return float(record["retry_at"] or 0) <= self.clock()

    async def _albums(
        self, summary: Summary, skips: Skips, albums: Sequence[AlbumCandidate]
    ) -> None:
        """The album pass (module docstring): each album due, one at a time, planned from
        its songs as they are now; the songs without its list get it, and what fails or
        cannot take it now is finished by a later pass."""
        records = await self._album_records()
        # (An album with songs given its list and others not - a write that failed, a song
        # that could not take it - may no longer be a candidate: a guest's song shows its
        # credit's album artists then. Its record brings it back.)
        known = {a.album_id for a in albums}
        albums = [*albums, *(
            AlbumCandidate(str(r["album_id"]), str(r["artist"]), "")
            for r in records.values()
            if r["state"] != "written" and r["names"] and str(r["album_id"]) not in known
        )]  # fmt: skip
        if not albums:
            return
        refs = await self.sources.album_refs()
        asked = 0
        for album in albums:
            if self.stopping() or (not self._enabled and not self.report):
                return
            if self.report and album.album_id in summary.listed_albums:
                continue  # (counted with its songs: the songs' pass gives it its list)
            evidence = refs.get(album.album_id, [])
            if not self._album_due(album, records.get(album.album_id), evidence):
                continue
            if asked:
                await anyio.sleep(self.pause)
            asked += 1
            async with self._writes:
                await self._album(album, skips, evidence, summary)

    async def _album(
        self, album: AlbumCandidate, skips: Skips, evidence: list[str], summary: Summary
    ) -> None:
        """One album of the pass, planned and listed or held."""
        # (Read again: an administrator may have confirmed its list since the pass began.)
        record = await self.store.fetchone(
            "SELECT * FROM album_artist_lists WHERE album_id = ?", [album.album_id]
        )
        if not self._album_due(album, record, evidence):
            return
        summary.albums_looked += 1
        owner = _owner_names(record, album.artist)
        try:
            plan = await (
                self._owner_plan(album, owner, evidence)
                if owner is not None
                else self._album_plan(album, skips)
            )
        except (Unavailable, CatalogError) as exc:
            # Only this album waits: a catalog that keeps failing is skipped for the
            # rest of the pass (``Skips``), and albums decided by what Shijhon has go on.
            summary.album_failed["catalog"] += 1
            await self._note_album(
                album, "failed", reason=_failure(exc), retry=FAILED_SECONDS, evidence=evidence
            )
            return
        if plan.held == "gone" and not self.report:  # (no record, unless for an undo)
            await self.store.execute(
                "DELETE FROM album_artist_lists WHERE album_id = ? AND tagged IS NULL",
                [album.album_id],
            )
        if plan.held:
            summary.album_held[plan.held] += 1
            summary.vetoes.update(plan.vetoed_by)
            if plan.held != "gone":
                await self._note_album(
                    album,
                    "held",
                    reason=plan.held,
                    source=plan.source,
                    names=plan.names,
                    retry=plan.retry,
                    evidence=plan.evidence,
                )
            return
        await self._list_album(album, plan, summary)

    async def _album_plan(self, album: AlbumCandidate, skips: Skips) -> AlbumPlan:
        """What an album gets: its list, the songs without it that can take it now, and
        those that cannot yet; or why it gets none."""
        songs = [
            s for s in await self.navidrome.songs_of_album(album.album_id) if not s.get("missing")
        ]
        if not songs:
            return AlbumPlan(held="gone", retry=FAILED_SECONDS)
        if any(_cased([str(s.get("albumArtist") or "")]) != _cased([album.artist]) for s in songs):
            return AlbumPlan(held="album_artist_differs")
        album.title = album.title or str(songs[0].get("album") or "")
        evidence = await self.sources.album_releases(album.album_id, skips)
        if evidence.missing:
            raise Unavailable(
                "a release of the album could not be asked", failed=[evidence.missing]
            )
        release = (
            await self.sources.album(
                album.artist,
                album.title,
                evidence.releases,
                skips,
                _track_list(songs),
            )
            if evidence.releases
            else Resolution("unresolved")
        )
        tracks = _by_tracks(album.artist, songs)
        refs = evidence.refs
        if release.state == "ambiguous":
            return AlbumPlan(held=release.source, vetoed_by=release.vetoed_by, evidence=refs)
        plan = AlbumPlan(evidence=refs, tag=evidence.recorded)
        if release.state == "resolved":
            if tracks is not None and tracks != release.names:
                return AlbumPlan(held="lists_differ", evidence=refs)
            plan.names, plan.source = release.names, release.source
        elif tracks is not None:
            plan.names, plan.source = tracks, "tracks"
        else:
            return AlbumPlan(held="no_list", evidence=refs)
        return await self._plan_members(plan, songs)

    async def _plan_members(self, plan: AlbumPlan, songs: Sequence[dict[str, Any]]) -> AlbumPlan:
        """The songs of an album without its list (``plan.names``) that can take it now,
        and those that cannot yet; held when a song lists other album artists."""
        wanted = _cased(plan.names)
        for song in songs:
            shown = _artists(song, "albumartist")
            if _cased(shown) == wanted:
                continue  # (it has the list)
            if len(shown) > 1:
                # Navidrome shows several album artists: the song's own album artists list
                # (another list: held), or its credit's when it names none (it needs one).
                own, why = await self._album_list_of(song)
                if own:
                    return AlbumPlan(held=OWN_LIST_DIFFERS, evidence=plan.evidence)
                if why:
                    plan.waiting[why] += 1
                    continue
            member, why = await self._member(song)
            if why == NOT_ALLOWED:
                plan.gated += 1
            elif why:
                plan.waiting[why] += 1
            elif member is not None:
                plan.members.append(member)
        return plan

    async def _owner_plan(
        self, album: AlbumCandidate, names: tuple[str, ...], evidence: list[str]
    ) -> AlbumPlan:
        """An album an administrator confirmed ``names`` for, planned as ``_album_plan``
        plans one but with those names: nothing is asked of the catalogs. Held, it keeps
        them and its source (a later pass plans it so again)."""
        songs = [
            s for s in await self.navidrome.songs_of_album(album.album_id) if not s.get("missing")
        ]
        if not songs:
            return AlbumPlan(held="gone", retry=FAILED_SECONDS)
        album.title = album.title or str(songs[0].get("album") or "")
        if any(_cased([str(s.get("albumArtist") or "")]) != _cased([album.artist]) for s in songs):
            plan = AlbumPlan(held="album_artist_differs", evidence=evidence)
        else:
            recorded = await self.store.fetchall(
                "SELECT ref FROM releases WHERE (album_id = ? OR owned_album_id = ?)"
                " AND removing_at IS NULL ORDER BY ref",
                [album.album_id, album.album_id],
            )
            plan = await self._plan_members(
                AlbumPlan(
                    evidence=evidence,
                    tag=[str(r["ref"]) for r in recorded],
                    names=names,
                    source=OWNER,
                ),
                songs,
            )
        plan.names, plan.source = names, OWNER
        return plan

    async def _album_list_of(self, song: Mapping[str, Any]) -> tuple[list[str] | None, str]:
        """The album artists a song's own tags list (``ALBUMARTISTS``, or several album
        artist values), None when they list none; and why they cannot be read now."""
        ident, relative = str(song.get("id") or ""), str(song.get("path") or "")
        if relative.startswith(self.placeholders):
            row = await self.engine.placeholder_row(ident) if self.engine else None
            if row is None:
                return None, "placeholder"
            listed = json.loads(row["tags"]).get(tagging.VORBIS_KEY["albumartists"])
            return (list(listed) if listed else None), ""
        try:
            return await anyio.to_thread.run_sync(_own_album_list, self.files.root, relative), ""
        except Exception as exc:  # (a file that cannot be read now: looked at again later)
            log.info("artist lists: a file's album artists not read (%s)", type(exc).__name__)
            return None, "unreadable"

    async def _member(self, song: dict[str, Any]) -> tuple[Member | None, str]:
        """A song of an album to list, and why it cannot take the list now ("": it can;
        ``NOT_ALLOWED``: a music folder file while that setting is off). Asked right before
        the album's writes, so a song a fill added since is not written unchecked."""
        ident, relative = str(song.get("id") or ""), str(song.get("path") or "")
        rows = await self.store.fetchall(
            "SELECT * FROM artist_lists WHERE key = ? OR song_id = ?", [ident, ident]
        )
        if any(r["phase"] for r in rows):
            return None, "busy"
        if any(r["state"] == "declined" for r in rows):
            return None, "declined"  # (changed after Shijhon wrote it: left alone)
        row = next(
            (r for r in rows if r["state"] == "written" or r["album_state"] == "written"),
            next((r for r in rows if r["key"] == ident), None),
        )
        if relative.startswith(self.placeholders):
            placeholder = await self.engine.placeholder_row(ident) if self.engine else None
            if placeholder is None:
                return None, "placeholder"
            if (
                placeholder["state"] == "delivered"
                and float(placeholder["last_used_at"] or 0) > self.clock() - IN_USE_SECONDS
            ):
                return None, "in_use"
            return Member(song, "placeholder", ident, relative), ""
        if self.imports is not None and relative.startswith(
            self.imports.imports.storage.folder + "/"
        ):
            if await self.imports.item_of(ident) is None:
                return None, "import_busy"
            return Member(song, "import", ident, relative, row), ""
        member = Member(song, "file", ident, relative, row)
        if not self._library:
            return member, NOT_ALLOWED
        why = await anyio.to_thread.run_sync(self.files.skip, relative)
        return (None, why) if why else (member, "")

    async def _list_album(self, album: AlbumCandidate, plan: AlbumPlan, summary: Summary) -> None:
        """The album's list given to the songs without it (files, the scans and the records
        span both databases: never while a backup notes the stores)."""
        async with fenced(self.fence):
            await self._list_album_fenced(album, plan, summary)

    async def _list_album_fenced(
        self, album: AlbumCandidate, plan: AlbumPlan, summary: Summary
    ) -> None:
        if self.stopping():
            return
        if self.report:
            if plan.gated:
                summary.albums_gated[plan.source] += 1
            else:
                summary.albums += 1
                summary.album_sources[plan.source] += 1
            summary.album_held.update(plan.waiting)
            return
        names = list(plan.names)
        # The releases' album tags first: songs a fill adds later are written with them,
        # also once every song has the list.
        tagged = await self._tag_releases(album, plan.tag, names)
        files = [m for m in plan.members if m.kind == "file"]
        imported = [m for m in plan.members if m.kind == "import"]
        placeholders = [m for m in plan.members if m.kind == "placeholder"]
        outcomes: dict[str, Made | ListError] = {}
        for member in files:
            await self._own_row(member, album)
        if files:
            outcomes |= await self.files.write_many(
                [self._album_entry(m, names, album) for m in files]
            )
        if imported:
            assert self.imports is not None
            outcomes |= await self.imports.write_many(
                [self._album_import_entry(m, names, album) for m in imported]
            )
        failures: Counter[str] = Counter()
        for member in files + imported:
            outcome = outcomes.get(member.key)
            if not isinstance(outcome, Made):
                failures[outcome.reason if isinstance(outcome, ListError) else "interrupted"] += 1
        for member in placeholders:
            if self.stopping():
                failures["interrupted"] += 1
                continue
            why = await self._list_placeholder(member, album, names)
            if why:
                failures[why] += 1
        given = len(plan.members) - sum(failures.values())
        retry: float | None
        if failures:
            reason, retry, state = failures.most_common(1)[0][0], FAILED_SECONDS, "failed"
            summary.album_failed.update(failures)
        elif plan.waiting:
            reason = plan.waiting.most_common(1)[0][0]
            retry, state = _retry(reason), "held"
            summary.album_held.update(plan.waiting)
        elif plan.gated:
            # (Looked at again as soon as the music folder's setting is on: ``once``.)
            reason, retry, state = NOT_ALLOWED, UNRESOLVED_SECONDS, "held"
            summary.album_held[NOT_ALLOWED] += plan.gated
        else:
            reason, retry, state = "", None, "written"
        if given:  # (one the songs' pass listed whole is counted there)
            summary.albums += 1
            summary.album_sources[plan.source] += 1
        await self._note_album(
            album,
            state,
            reason=reason,
            source=plan.source,
            names=plan.names,
            retry=retry,
            evidence=plan.evidence,
            tagged=tagged,
        )

    async def _tag_releases(
        self, album: AlbumCandidate, refs: Sequence[str], names: list[str]
    ) -> dict[str, list[str]]:
        """The album's recorded releases given the list in their album tags (those that
        had none), recorded in the album's ``tagged`` before any is written (a stop in
        between leaves a receipt the undo finds); returns every release the pass gave it,
        those of earlier passes too, with the list each was given.

        The releases that had a list of their own before Shijhon's first write of the
        album's list are recorded in ``found`` then, once (the undo leaves them; ``found``
        set, even empty, also says that a write of the album's list began). Never later:
        a list a release has by then is one a fill copied from songs Shijhon listed. Nor
        a list that is one Shijhon gave the album's songs before (a fill's copy too)."""
        record = await self.store.fetchone(
            "SELECT tagged, found FROM album_artist_lists WHERE album_id = ?", [album.album_id]
        )
        tagged: dict[str, list[str]] = (
            json.loads(record["tagged"] or "{}") if record is not None else {}
        )
        snapshot = record["found"] if record is not None else None
        first = snapshot is None
        found: dict[str, list[str]] = json.loads(snapshot) if snapshot is not None else {}
        if self.engine is None:
            return tagged
        given: list[str] = []
        shijhons = (await self._known_lists(album.album_id)).get(album.album_id, set())
        for ref in refs:
            release = await self.store.fetchone(
                "SELECT album_tags FROM releases WHERE ref = ?", [ref]
            )
            if release is None:
                continue
            own = json.loads(release["album_tags"]).get("albumartists")
            if own is not None:
                if first and ref not in tagged and tuple(own) not in shijhons:
                    found[ref] = list(own)  # (not Shijhon's: left when off)
                continue
            tagged.setdefault(ref, names)
            given.append(ref)
        await self.store.execute(
            "INSERT INTO album_artist_lists (album_id, artist, state, reason, names,"
            " evidence, tagged, found, updated_at, retry_at) VALUES (?, ?, 'failed',"
            " 'interrupted', ?, '[]', ?, ?, ?, ?) ON CONFLICT (album_id) DO UPDATE SET"
            " tagged = excluded.tagged, found = excluded.found,"
            " names = COALESCE(album_artist_lists.names, excluded.names)",
            [album.album_id, album.artist, json.dumps(names), json.dumps(tagged) if tagged
             else None, json.dumps(found), self.clock(), self.clock()],
        )  # fmt: skip
        for ref in given:
            await self.engine.list_album_artists(ref, tagged[ref], owned=True)
        if self.step is not None:
            await self.step("album releases tagged")
        return tagged

    async def _list_placeholder(
        self, member: Member, album: AlbumCandidate, names: list[str]
    ) -> str:
        """A placeholder (silent or delivered audio) given the album's list; its row in
        ``artist_lists`` is written first, so a stop never leaves a list Shijhon gave it
        unrecorded. Returns why not ("": done)."""
        assert self.engine is not None
        await self.store.execute(
            "INSERT INTO artist_lists (key, song_id, kind, path, artist, state, album_state,"
            " album_artists, album_id, updated_at) VALUES (?, ?, 'placeholder', ?, ?,"
            " 'unresolved', 'written', ?, ?, ?) ON CONFLICT (key) DO UPDATE SET"
            " path = excluded.path, album_state = 'written',"
            " album_artists = excluded.album_artists, album_id = excluded.album_id,"
            " updated_at = excluded.updated_at, retry_at = NULL",
            [
                member.key,
                member.key,
                member.relative,
                str(member.song.get("artist") or ""),
                json.dumps(names),
                album.album_id,
                self.clock(),
            ],
        )
        try:
            await self.engine.list_album_artists_of(member.key, names)
            return ""
        except (ReplaceError, MaterializeError, NavidromeError) as exc:
            log.info("artist lists: a placeholder not given its album's list now: %s", exc)
        row = await self.engine.placeholder_row(member.key)
        listed = json.loads(row["tags"]).get(tagging.VORBIS_KEY["albumartists"]) if row else None
        if listed != names:  # (nothing given: no record of it)
            await self.store.execute(
                "DELETE FROM artist_lists WHERE key = ? AND kind = 'placeholder'", [member.key]
            )
        return "placeholder"

    async def _undo_albums(self, summary: Summary) -> None:
        """Turned off: the album lists the pass gave Shijhon's placeholders and its
        releases' album tags taken out again, where they are still those it gave."""
        if self.engine is None:
            return
        known = await self._known_lists()
        rows = await self.store.fetchall(
            "SELECT * FROM artist_lists WHERE kind = 'placeholder' AND album_state = 'written'"
            " AND (retry_at IS NULL OR retry_at <= ?) ORDER BY album_id, key",
            [self.clock()],
        )
        key = tagging.VORBIS_KEY["albumartists"]
        for row in rows:
            if self.stopping() or self._enabled:
                return  # (on again meanwhile)
            current = await self.engine.placeholder_row(str(row["key"]))
            names = json.loads(row["album_artists"] or "null")
            if current is not None and json.loads(current["tags"]).get(key) == names:
                try:
                    await self.engine.list_album_artists_of(str(row["key"]), None)
                    summary.undone += 1
                except (ReplaceError, MaterializeError, NavidromeError) as exc:
                    log.info("artist lists: a placeholder keeps its album's list for now: %s", exc)
                    summary.failed["placeholder"] += 1
                    await self.store.execute(
                        "UPDATE artist_lists SET retry_at = ? WHERE key = ?",
                        [self.clock() + FAILED_SECONDS, row["key"]],
                    )
                    continue
            elif current is not None:
                summary.declined += 1  # (another list by now: left as it is)
            await self.store.execute(
                "DELETE FROM artist_lists WHERE key = ? AND kind = 'placeholder'", [row["key"]]
            )
        for record in await self.store.fetchall(
            "SELECT album_id, tagged FROM album_artist_lists WHERE tagged IS NOT NULL"
        ):
            for ref, names in json.loads(record["tagged"]).items():
                await self.engine.unlist_album_artists(ref, names)
            await self.store.execute(
                "UPDATE album_artist_lists SET tagged = NULL WHERE album_id = ?",
                [record["album_id"]],
            )
        await self._unlist_copies(summary, known)

    async def _known_lists(self, album_id: str | None = None) -> dict[str, set[tuple[str, ...]]]:
        """album ID -> the album lists the pass gave the album's songs or releases (only
        ``album_id``'s, when given)."""
        known: dict[str, set[tuple[str, ...]]] = {}
        only = [album_id, album_id]
        # (What Shijhon wrote: an album's list once a write of it began - ``found`` noted
        # at the write's start -, not the list a held album was planned with. A record
        # from before ``found`` (migration 0049) names no list of its own here: only its
        # receipts do, so the undo never takes a list it cannot tell is Shijhon's. A list
        # one of its releases had of its own is ``found``: the sweep leaves it.)
        for record in await self.store.fetchall(
            "SELECT album_id, names, tagged, found FROM album_artist_lists"
            " WHERE ? IS NULL OR album_id = ?",
            only,
        ):
            lists = known.setdefault(str(record["album_id"]), set())
            if record["names"] and record["found"] is not None:
                lists.add(tuple(json.loads(record["names"])))
            lists.update(tuple(n) for n in json.loads(record["tagged"] or "{}").values())
        for row in await self.store.fetchall(
            # (Undone too: an undo clears ``album_state`` before this sweep, and a fill may
            # have copied the list a song's write gave before the album pass noted it.)
            "SELECT album_id, album_artists FROM artist_lists"
            " WHERE album_artists IS NOT NULL AND album_id IS NOT NULL"
            " AND (? IS NULL OR album_id = ?)",
            only,
        ):
            if row["album_artists"]:
                known.setdefault(str(row["album_id"]), set()).add(
                    tuple(json.loads(row["album_artists"]))
                )
        return known

    async def _unlist_copies(
        self, summary: Summary, known: dict[str, set[tuple[str, ...]]]
    ) -> None:
        """Turned off: an album list the pass gave that a fill copied on - into a filled
        release's album tags (from an owned song or from another release of the album)
        and so into its placeholders, also those a partial pass did not reach - taken out
        of Shijhon's own songs and releases too. Only a list the pass gave that album."""
        assert self.engine is not None
        # Releases that had a list of their own when the album was listed (and so their
        # songs): not a copy of Shijhon's.
        found = {
            ref
            for record in await self.store.fetchall(
                "SELECT found FROM album_artist_lists WHERE found IS NOT NULL"
            )
            for ref in json.loads(record["found"])
        }
        for release in await self.store.fetchall(
            "SELECT ref, owned_album_id, album_tags FROM releases"
            " WHERE owned_album_id IS NOT NULL"
            " AND json_extract(album_tags, '$.albumartists') IS NOT NULL"
        ):
            names = json.loads(release["album_tags"])["albumartists"]
            if str(release["ref"]) in found:
                continue
            if tuple(names) in known.get(str(release["owned_album_id"]), ()):
                await self.engine.unlist_album_artists(str(release["ref"]), names)
        key = tagging.VORBIS_KEY["albumartists"]
        for row in await self.store.fetchall(
            "SELECT p.song_id, p.tags, p.release_ref, r.owned_album_id FROM placeholders p"
            " JOIN releases r ON r.ref = p.release_ref WHERE r.owned_album_id IS NOT NULL"
            " AND json_extract(p.tags, '$.albumartists') IS NOT NULL"
        ):
            names = json.loads(row["tags"])[key]
            if str(row["release_ref"]) in found:
                continue
            if tuple(names) not in known.get(str(row["owned_album_id"]), ()):
                continue
            if self.stopping() or self._enabled:
                return
            try:
                await self.engine.list_album_artists_of(str(row["song_id"]), None)
                summary.undone += 1
            except (ReplaceError, MaterializeError, NavidromeError) as exc:
                log.info("artist lists: a placeholder keeps its album's list for now: %s", exc)
                summary.failed["placeholder"] += 1  # (tried again at the next pass)

    async def _own_row(self, member: Member, album: AlbumCandidate) -> None:
        """A library file's row, before its write (the write's intent is kept there); a
        song without its own outcome yet is due for its own list as before."""
        if member.row is None:
            await self.store.execute(
                "INSERT INTO artist_lists (key, song_id, kind, path, artist, state, album_id,"
                " updated_at, retry_at) VALUES (?, ?, 'file', ?, ?, 'unresolved', ?, ?, NULL)"
                " ON CONFLICT (key) DO NOTHING",
                [
                    member.key,
                    member.key,
                    member.relative,
                    str(member.song.get("artist") or ""),
                    album.album_id,
                    self.clock(),
                ],
            )
            member.row = await self.store.fetchone(
                "SELECT * FROM artist_lists WHERE key = ?", [member.key]
            )

    def _album_settled(
        self, member: Member, names: list[str]
    ) -> Callable[[dict[str, Any] | None, int], bool]:
        """Whether Navidrome shows a file with the album's list, its song ID, path and
        album as they were."""
        album_id = str(member.song.get("albumId") or "")
        shown = str(member.song.get("albumArtist") or "")

        def settled(song: dict[str, Any] | None, size: int) -> bool:
            return (
                song is not None
                and not song.get("missing")
                and song.get("path") == member.relative
                and song.get("size") == size
                and str(song.get("albumId") or "") == album_id
                and str(song.get("albumArtist") or "") == shown
                and _cased(_artists(song, "albumartist")) == _cased(names)
            )

        return settled

    def _album_entry(self, member: Member, names: list[str], album: AlbumCandidate) -> Entry:
        """A library file's write of the album's list alone, added to its record - unless
        the file changed since Shijhon's last write (``_kept``): that write is the owner's
        now (left alone), and the record names this write alone."""
        row = member.row

        def commit(made: Made) -> tuple[str, list[Any]]:
            kept = _kept(row, made)
            previous: dict[str, None] = json.loads(row["previous"] or "{}") if kept else {}
            previous["albumartists"] = None
            if made.pinned:
                previous["albumartist"] = None
            before = (
                (row["size_before"], row["sha_before"], row["raw_before"])
                if kept
                else (made.size_before, made.sha_before, made.raw_before)
            )
            state, reason = _own_state(row, kept)
            return (
                "UPDATE artist_lists SET state = ?, reason = ?, album_state = 'written',"
                " album_artists = ?, previous = ?, album_id = ?, size_before = ?,"
                " sha_before = ?, raw_before = ?, size_after = ?, sha_after = ?,"
                " phase = 'drop', updated_at = ? WHERE key = ?",
                [
                    state,
                    reason,
                    json.dumps(names),
                    json.dumps(previous),
                    album.album_id,
                    *before,
                    made.size,
                    made.sha256,
                    self.clock(),
                    member.key,
                ],
            )

        request = {"values": {"albumartists": names}, "pin": True, "artist": None}
        return Entry(member.key, member.relative, request, self._album_settled(member, names),
                     commit, check=self._allowed)  # fmt: skip

    def _album_import_entry(
        self, member: Member, names: list[str], album: AlbumCandidate
    ) -> tuple[str, dict[str, Any], Any, dict[str, Any]]:
        record = {
            "part": "album",
            "album_artists": names,
            "album_id": album.album_id,
            "artist": str(member.song.get("artist") or ""),
        }
        request = {"values": {"albumartists": names}, "pin": True, "artist": None}
        return member.key, request, self._album_settled(member, names), record

    async def _note_album(
        self,
        album: AlbumCandidate,
        state: str,
        *,
        reason: str = "",
        source: str = "",
        names: Sequence[str] | None = None,
        retry: float | None = None,
        evidence: Sequence[str] = (),
        tagged: Mapping[str, Sequence[str]] | None = None,
    ) -> None:
        if self.report:
            return
        await self.store.execute(
            "INSERT INTO album_artist_lists (album_id, artist, state, reason, source, names,"
            " evidence, tagged, updated_at, retry_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (album_id) DO UPDATE SET artist = excluded.artist,"
            " state = excluded.state, reason = excluded.reason, source = excluded.source,"
            " names = COALESCE(excluded.names, album_artist_lists.names),"
            " evidence = excluded.evidence,"
            " tagged = COALESCE(excluded.tagged, album_artist_lists.tagged),"
            " updated_at = excluded.updated_at, retry_at = excluded.retry_at",
            [
                album.album_id,
                album.artist,
                state,
                reason,
                source,
                json.dumps(list(names)) if names else None,
                json.dumps(list(evidence)),
                json.dumps(dict(tagged)) if tagged else None,
                self.clock(),
                self.clock() + retry if retry is not None else None,
            ],
        )

    # --- splits an administrator confirms -----------------------------------------

    async def proposals(self, *, quick: bool = False) -> list[Proposal]:
        """The albums an administrator may give the list ``names.split`` proposes: held
        because no source confirmed the separate artists of their text (``CONFIRMABLE``),
        not about to be asked about again (their retry not due, their releases as they
        were), and whose text it cuts; by artist. None while the setting is off or passes
        only report. ``quick``: their releases not compared (whether there are any, for a
        page that only links the list)."""
        if not self._enabled or self.report:
            return []
        marks = ",".join("?" * len(CONFIRMABLE))
        rows = await self.store.fetchall(
            "SELECT * FROM album_artist_lists"  # noqa: S608
            f" WHERE state = 'held' AND reason IN ({marks}) AND retry_at > ?"
            " ORDER BY artist COLLATE NOCASE, album_id",
            [*sorted(CONFIRMABLE), self.clock()],
        )
        if not rows:
            return []
        refs = {} if quick else await self.sources.album_refs()
        found = []
        for row in rows:
            album_id, artist = str(row["album_id"]), str(row["artist"])
            if not quick and not self._offered(row, artist, refs.get(album_id, [])):
                continue  # (its releases changed: the next pass asks about it at once)
            names = split(artist)
            if names is not None:
                found.append(Proposal(album_id, artist, tuple(names), str(row["reason"])))
        return found

    def _offered(self, record: Any, artist: str, evidence: list[str]) -> bool:
        """Whether an album's record makes it one ``proposals`` offers, its releases now
        being ``evidence``."""
        return (
            record is not None
            and record["artist"] == artist
            and record["state"] == "held"
            and record["reason"] in CONFIRMABLE
            and float(record["retry_at"] or 0) > self.clock()
            and json.loads(record["evidence"] or "[]") == evidence
        )

    async def shown(self, album_id: str, artist: str, names: Sequence[str] = ()) -> str | None:
        """An offered album's title, while Navidrome still credits it to its joined
        ``artist`` text alone and no song of it shows other album artists than ``names``
        (else None: it changed since the pass held it, or a file lists others already)."""
        try:
            songs = await self.navidrome.songs_of_album(album_id)
        except NavidromeError:
            return None
        songs = [s for s in songs if not s.get("missing")]
        if not songs or any(
            _cased([str(s.get("albumArtist") or "")]) != _cased([artist]) for s in songs
        ):
            return None
        shown = [_cased(_artists(s, "albumartist")) for s in songs]
        if all(people != _cased([artist]) for people in shown):
            return None
        if names and any(len(p) > 1 and p != _cased(names) for p in shown):
            return None
        return str(songs[0].get("album") or "")

    async def confirm(self, album_id: str, artist: str) -> Confirmed:
        """An administrator's yes to the split ``proposals`` offered for an album whose
        album artist text is ``artist``: the album listed as the album pass lists one, with
        the source "owner" (module docstring). "stale", with nothing written, when the album
        is not offered so now."""
        async with self._writes:
            if not self._enabled or self.report or self.stopping():
                return Confirmed("stale", "off")
            record = await self.store.fetchone(
                "SELECT * FROM album_artist_lists WHERE album_id = ?", [album_id]
            )
            names = split(artist)
            evidence = (await self.sources.album_refs()).get(album_id, [])
            # (As ``proposals`` offers it, now: its releases or its retry may have changed
            # while the confirmation waited for the writer's lock.)
            if names is None or not self._offered(record, artist, evidence):
                return Confirmed("stale", "changed")
            # (And as the page shows it: every song may have the list by now.)
            if await self.shown(album_id, artist, names) is None:
                return Confirmed("stale", "changed")
            album = AlbumCandidate(album_id, artist, "")
            plan = await self._owner_plan(album, tuple(names), evidence)
            if plan.held:  # (the album changed since the pass held it: it decides again)
                return Confirmed("stale", plan.held, title=album.title)
            # The decision first: a stop from here on leaves an album the next pass finishes
            # with these names (and the undo finds), whatever it had written.
            await self._note_album(
                album,
                "failed",
                reason="interrupted",
                source=OWNER,
                names=names,
                retry=0.0,
                evidence=evidence,
            )
            summary = Summary()
            await self._list_album(album, plan, summary)
            after = await self.store.fetchone(
                "SELECT state, reason, source FROM album_artist_lists WHERE album_id = ?",
                [album_id],
            )
            if after is None or after["source"] != OWNER:
                return Confirmed("stale", "interrupted", title=album.title)  # (stopping)
            given = len(plan.members) - sum(summary.album_failed.values())
            log.info(
                "artist lists: an administrator confirmed album %s's %d artists: %d song(s)"
                " given the list, %s",
                album_id,
                len(names),
                given,
                after["state"],
            )
            return Confirmed(
                str(after["state"]),
                str(after["reason"] or ""),
                tuple(names),
                album.title,
                given,
            )

    # --- music imports being published ---------------------------------------------

    async def publish_names(
        self, facts: Mapping[str, Any], skips: Skips | None = None
    ) -> tuple[list[str], str] | None:
        """The list of a file a music import is about to publish, from its probe's facts
        (``ImportLists.at_publish``): when the setting is on and a catalog gives one within
        a short time; the linked catalog item is not asked (it has none yet). Raises when
        the catalogs failed or were slow (``ImportLists.at_publish_batch`` counts it)."""
        if not self._enabled or self.report:
            return None
        artist = str(facts.get("artist") or "")
        if not maybe_joined(artist) or fold(artist) in NOT_ARTISTS:
            return None
        isrcs = facts.get("isrcs")
        subject = Subject(
            song_id="",
            artist=artist,
            title=str(facts.get("title") or ""),
            duration_ms=int(facts.get("duration_ms") or 0),
            isrcs=tuple(str(i).upper() for i in isrcs) if isinstance(isrcs, list) else (),
        )
        with anyio.fail_after(PUBLISH_SECONDS):  # (slow or failing: a miss for the batch)
            found = await self.sources.resolve(subject, link=False, skips=skips)
        if found.state == "resolved":
            return list(found.names), found.source
        return None


def _owner_names(record: Any, artist: str) -> tuple[str, ...] | None:
    """The list an administrator confirmed for an album (``record``), while its album
    artist text is still the one confirmed and those names are exactly that text."""
    if record is None or record["source"] != OWNER or not record["names"]:
        return None
    names = json.loads(record["names"])
    if record["artist"] != artist or listed(artist, names) != names:
        return None
    return tuple(names)


def _track_list(songs: Iterable[Mapping[str, Any]]) -> list[tuple[str, int]]:
    """An album's songs in order, as (title, length in ms): what MusicBrainz's album must
    have to override a one-artist answer (``Sources.album``)."""
    ordered = sorted(
        songs, key=lambda s: (int(s.get("discNumber") or 1), int(s.get("trackNumber") or 0))
    )
    return [(str(s.get("title") or ""), int(float(s.get("duration") or 0) * 1000)) for s in ordered]


def _by_tracks(text: str, songs: Sequence[Mapping[str, Any]]) -> tuple[str, ...] | None:
    """An album's list from its songs: when Navidrome credits every song to the same
    artists, and their names are exactly the album's text (its spelling of each)."""
    lists = {tuple(_cased(_artists(s))) for s in songs}
    if len(lists) != 1:
        return None
    names = _artists(songs[0])
    spelled = listed(text, names) if len(names) > 1 else None
    return tuple(spelled) if spelled is not None else None


def _retry(why: str) -> float:
    """When an album held for a song that cannot take its list is looked at again."""
    return SKIPPED_SECONDS if why in _LASTING else FAILED_SECONDS


def _kept(row: Any, made: Made) -> bool:
    """Whether a file's earlier record stays with a new write: when it records a write and
    the file is still as that write left it (else the file was changed since - its tags are
    the owner's now, and an undo must not take them out)."""
    return (
        row is not None
        and (row["state"] == "written" or row["album_state"] == "written")
        and (made.size_before, made.sha_before) == (row["size_after"], row["sha_after"])
    )


def _own_state(row: Any, kept: bool) -> tuple[str, str]:
    """A file's own outcome after another write: as it was, unless its own list's write
    was overtaken by a change since (``_kept``): left alone then, as a changed file is."""
    if row is None:
        return "unresolved", ""
    if row["state"] == "written" and not kept:
        return "declined", "changed"
    return str(row["state"]), str(row["reason"])


def _own_album_list(root: Any, relative: str) -> list[str] | None:
    """The album artists a library file's tags list (``ALBUMARTISTS``, or several album
    artist values), None when they list none."""
    top = os.path.realpath(root)
    path = os.path.realpath(os.path.join(top, relative))
    if os.path.commonpath([top, path]) != top:
        raise ValueError("outside the library")
    tags = tagging.album_tags_of(Path(path))
    listed = tags.get("albumartists") or (
        tags["albumartist"] if len(tags.get("albumartist") or []) > 1 else None
    )
    return list(listed) if listed else None


def _adding(candidate: Candidate, album_names: list[str] | None) -> list[str] | None:
    """The album's list a song's write adds: none when Navidrome shows it already (the
    album pass gave it)."""
    if not album_names or _cased(_artists(candidate.song, "albumartist")) == _cased(album_names):
        return None
    return album_names

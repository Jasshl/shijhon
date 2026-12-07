"""Owner-bound intake and frozen review: jobs, uploads, probing, matches with the library
and approval. ``MusicImports`` (``service.py``) builds on it.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import signal
import sqlite3
import sys
import time
import unicodedata
from collections.abc import AsyncIterable, Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import aiosqlite
import anyio

from shijhon.collection.contracts import Access, CollectionError
from shijhon.locks import KeyedLocks, Pause
from shijhon.matching import covers
from shijhon.matching.grouping import DEFAULT_RULE, AlbumRule, album_artist
from shijhon.matching.normalize import fold
from shijhon.music_imports import tagmap
from shijhon.music_imports.assets import AssetResolver
from shijhon.music_imports.catalog_audio import CatalogSongAudio
from shijhon.music_imports.facts import first_track_artist
from shijhon.music_imports.model import (
    FORMATS,
    MANIFEST_PAGE_SIZE,
    NATIVE_REJECTED,
    ImportError,
    ImportLimits,
    ManifestEntry,
    NativeFile,
    relative_path,
    scanner_ignored_path,
)
from shijhon.music_imports.overlap import (
    CATALOG,
    CATALOG_SONG,
    COPY,
    DUPLICATE,
    HELD,
    LINKED,
    LOW_QUALITY,
    NEW,
    UNSURE,
    CatalogFound,
    Decision,
    Incoming,
    LibraryAlbum,
    LibrarySong,
    Tags,
    classify,
)
from shijhon.music_imports.paths import Destinations
from shijhon.music_imports.storage import Storage
from shijhon.music_imports.upgrade import Upgrades
from shijhon.quality import Minimum
from shijhon.store import Store

if TYPE_CHECKING:
    from shijhon.music_imports.lists import ImportLists
    from shijhon.navidrome.album_rule import AlbumGrouping

log = logging.getLogger(__name__)

Scan = Callable[[Sequence[str]], Awaitable[None]]


NativeLookup = Callable[[str, str, str], Awaitable[NativeFile | None]]


Refresh = Callable[[str, str], Awaitable[None]]


# The importing caller's own native read of one song (``CallerLibrary.song``) and of a
# cover (``CallerLibrary.artwork``): matches with the library are checked with them.
NativeSong = Callable[[str, str, str], Awaitable[Mapping[str, Any]]]


Artwork = Callable[[str, str, str], Awaitable[tuple[bytes, str]]]


# The importing person's minimum audio quality, by user ID (``services.quality``).
MinimumOf = Callable[[str], Awaitable[Minimum]]


class CatalogVersions(Protocol):
    """A low-quality album's catalog version (``music_imports/catalog_route.py``)."""

    async def find(self, items: Sequence[Incoming]) -> CatalogFound | None: ...

    async def add(
        self,
        release: str,
        tracks: Sequence[str],
        *,
        fingerprint: str,
        authorize: Callable[[], Awaitable[None]],
        owner: str,
    ) -> dict[str, str]: ...


_KEY = re.compile(r"[A-Za-z0-9_.:-]{1,160}\Z")


_DIGEST = re.compile(r"[0-9a-f]{64}\Z")


UPLOAD_AUTH_SECONDS = 1.0


_FINISHED = (
    "received",
    "eligible",
    "excluded",
    "placing",
    "placed",
    "complete",
    # Music the library already has (``overlap.py``): linked, not published.
    "matched",
    "linked",
    # Not published: a duplicate in the selection, or held back.
    "skipped",
    # Published as a copy with an album's tags: being made, and the retained original.
    "copying",
    "joined",
    # Below the person's minimum: the catalog's version is added at publication.
    "catalog",
)


# Item state after the review's decision (a low-quality album's: by its route).
_STATE_OF = {NEW: "eligible", UNSURE: "eligible", COPY: "copying", LINKED: "matched",
             CATALOG_SONG: "matched", DUPLICATE: "skipped", HELD: "skipped",
             LOW_QUALITY: "skipped"}  # fmt: skip


_RECLASSIFIED = ("matched", "skipped", "copying", "joined", "catalog")


# A file the quality gate looked at (``match.below_minimum``), as SQL reads it.
_BELOW = (
    "(CASE WHEN json_valid(i.match) THEN json_extract(i.match,'$.below_minimum') END IS NOT NULL)"
)


# The files a status page shows: 0 all, 1 those needing a look, 2 those the library
# already had or that join its albums (``?`` three times: the view).
_SHOWN = (
    "(?=0 OR (?=1 AND (i.state IN ('rejected','excluded') OR i.warnings<>'[]'"
    " OR i.error='indexing' OR i.outcome IN ('held','unsure','low_quality') OR " + _BELOW + "))"
    " OR (?=2 AND (i.outcome IN"
    " ('linked','catalog_song','duplicate','held','unsure','copy','low_quality')"
    " OR i.error='indexing' OR " + _BELOW + " OR i.upgraded_from<>'')))"
)


_STATUS_COUNTS = (  # constant fragments only
    "SELECT j.id,j.state,j.revision,j.error,"  # noqa: S608
    "coalesce(sum(i.derived_from=''),0) AS total_files,"
    "coalesce(sum(CASE WHEN i.derived_from='' THEN i.expected_size ELSE 0 END),0)"
    " AS total_bytes,"
    "coalesce(sum(i.received_size>0 AND i.derived_from=''),0) AS received_files,"
    "coalesce(sum(CASE WHEN i.derived_from='' THEN i.received_size ELSE 0 END),0)"
    " AS received_bytes,"
    "coalesce(sum(i.state IN ('eligible','placing','placed','complete')"
    " AND i.error<>'indexing'),0)"
    " AS eligible_files,"
    "coalesce(sum(CASE WHEN i.state IN ('eligible','placing','placed','complete')"
    " AND i.error<>'indexing' THEN i.expected_size ELSE 0 END),0) AS eligible_bytes,"
    "coalesce(sum(i.state='complete'),0) AS complete_files,"
    "coalesce(sum(i.state='rejected'),0) AS rejected_files,"
    "coalesce(sum(i.state='excluded'),0) AS excluded_files,"
    "coalesce(sum(i.state IN ('matched','linked') AND i.outcome<>'low_quality'),0)"
    " AS linked_files,"
    "coalesce(sum(i.state='linked' AND i.outcome<>'low_quality'),0) AS linked_done_files,"
    "coalesce(sum(i.outcome='low_quality' AND i.state IN ('catalog','matched','linked')),0)"
    " AS low_quality_files,"
    "coalesce(sum(i.outcome='low_quality' AND i.state='skipped'),0) AS unchecked_files,"
    "coalesce(sum(i.derived_from='' AND i.outcome<>'low_quality' AND " + _BELOW + "),0)"
    " AS below_minimum_files,"
    "coalesce(sum(i.state IN ('matched','linked') AND i.outcome='catalog_song'),0)"
    " AS catalog_files,"
    "coalesce(sum(i.state='skipped' AND i.outcome='duplicate'),0) AS duplicate_files,"
    "coalesce(sum((i.state='skipped' AND i.outcome='held')"
    " OR (i.state='placed' AND i.error='indexing')),0) AS held_files,"
    "coalesce(sum(i.derived_from<>'' AND i.state<>'discarding'),0) AS copy_files,"
    "coalesce(sum(i.derived_from='' AND i.outcome='unsure'),0) AS unsure_files,"
    "coalesce(sum(i.state='copying'),0) AS copying_files,"
    "count(CASE WHEN i.derived_from='' AND " + _SHOWN + " THEN i.id END) AS filtered_total"
    " FROM music_import_jobs j LEFT JOIN music_import_items i ON i.job_id=j.id"
    " WHERE j.id=? GROUP BY j.id"
)


_STATUS_ITEMS = (  # constant fragments only
    "SELECT i.id,i.client_key,i.display_path AS path,i.expected_size AS size,"  # noqa: S608
    "i.state,i.attempt,i.warnings,i.error,i.digest AS sha256,i.song_id,"
    "CASE WHEN i.error='indexing' THEN 'held'"
    " ELSE i.outcome END AS outcome,"
    "i.match,i.distinct_song AS distinct_song,coalesce(d.state,'') AS copy_state,"
    "coalesce(json_extract(CASE WHEN json_valid(i.facts) THEN i.facts END,"
    "'$.keep_files'),0) AS keep_files,"
    "coalesce(d.song_id,'') AS copy_song_id,coalesce(l.audio,'') AS audio,"
    "CASE WHEN d.id IS NULL THEN i.upgraded_from ELSE d.upgraded_from END AS upgraded"
    " FROM music_import_items i LEFT JOIN music_import_items d"
    # Copies always name a nonempty original ID. State this explicitly so SQLite
    # uses the partial derived_from index instead of scanning every item per row.
    " ON d.derived_from<>'' AND d.derived_from=i.id AND d.state<>'discarding'"
    " LEFT JOIN music_import_links l ON l.item_id=i.id"
    " WHERE i.job_id=? AND i.derived_from='' AND " + _SHOWN + " ORDER BY i.id LIMIT ? OFFSET ?"
)


# Stop keeps reserved what an unplaced item retains: its received bytes. A linked file's
# reservation goes only once its bytes are deleted (``MusicImports._release_linked``,
# which also does it for stopped imports), and so does a given-up or unfinished copy's
# (``discarding``: ``MusicImports._discard_copies``), and a file given its artist list
# before it was placed, whose copy and original both stay until deleted (or a copy being
# made or given up: ``artist_lists`` row in phase 'write'; ``music_imports/lists.py``).
_RELEASE_UNPLACED = (
    "UPDATE music_import_items SET reserved_size="
    "CASE WHEN received_cleanup='deleted' THEN 0"
    " WHEN state='linked' AND outcome IN ('linked','low_quality') THEN reserved_size"
    " WHEN state='discarding' THEN reserved_size"
    " WHEN EXISTS(SELECT 1 FROM artist_lists a WHERE a.kind='import'"
    " AND a.item_id=music_import_items.id AND (a.phase='write' OR (a.state='written'"
    " AND a.staging_after=music_import_items.staging_name))) THEN reserved_size"
    " ELSE received_size END"
    " WHERE job_id=? AND state NOT IN ('uploading','placing','placed','complete')"
)


# Terminal jobs cannot publish these rows again. Preserve every placed/uncertain
# file, its retained source, audio link, upgrade intent/history and removal receipt.
# The item's ordinary state and received_size stay intact for its frozen report.
_UNPUBLISHED = (
    "i.received_cleanup<>'deleted' AND i.received_cleanup_error=''"
    " AND ((j.state='canceled' AND i.state IN"
    " ('declared','received','eligible','rejected','excluded','skipped','matched',"
    " 'copying','joined'))"
    " OR (j.state='done' AND i.state IN ('rejected','excluded','skipped')))"
    " AND i.upgrade='' AND i.upgraded_from='' AND i.song_id='' AND i.track_key=''"
    " AND NOT EXISTS(SELECT 1 FROM music_import_links l WHERE l.item_id=i.id)"
    " AND NOT EXISTS(SELECT 1 FROM music_import_removal_items r WHERE r.item_id=i.id)"
    " AND NOT EXISTS(SELECT 1 FROM music_import_items d WHERE d.derived_from<>''"
    " AND d.derived_from=i.id AND (d.state IN ('placing','placed','complete')"
    " OR d.upgrade<>'' OR d.upgraded_from<>''))"
)


COPY_SLACK = 1024**2  # a copy's tags may be larger than the original's


_DEFAULT_LIMITS = ImportLimits()


RECEIVED_CLEANUP_BATCH = 500


def _state_of(decision: Decision) -> str:
    """The item state a review decision gives (a low-quality album waits for its catalog
    version at publication, or - the catalog unreachable - is not added; a song published
    as a copy carrying an album's tags, also an unsure one, has it made first)."""
    if decision.outcome == LOW_QUALITY and decision.gate.get("route") == CATALOG:
        return "catalog"
    if decision.outcome in (COPY, UNSURE) and decision.tags_from:
        return "copying"
    return _STATE_OF[decision.outcome]


def _facts(item: Mapping[str, Any]) -> dict[str, Any]:
    try:
        facts = json.loads(item.get("facts") or "{}")
    except ValueError:
        return {}
    return facts if isinstance(facts, dict) else {}


def _keep_files(item: Mapping[str, Any]) -> bool:
    return _facts(item).get("keep_files") is True


def _album_of_facts(item: Mapping[str, Any]) -> tuple[str, str] | None:
    """The album a file names (folded name and album artist), None without a name."""
    facts = _facts(item)
    name = fold(str(facts.get("album") or ""))
    if not name:
        return None
    return name, fold(Incoming(str(item.get("id") or ""), facts).album_artist)


def _key(value: str) -> None:
    if not isinstance(value, str) or not _KEY.fullmatch(value):
        raise ImportError("invalid", "Choose a valid request or file key.")


def _path(value: str) -> str:
    return relative_path(value)


def _path_nodes(path: str) -> list[tuple[str, str, bool]]:
    parts = path.split("/")
    return [
        (
            unicodedata.normalize("NFC", unicodedata.normalize("NFC", prefix).casefold()),
            prefix,
            n == len(parts),
        )
        for n in range(1, len(parts) + 1)
        for prefix in ["/".join(parts[:n])]
    ]


class Intake:
    def __init__(
        self,
        store: Store,
        access: Access,
        *,
        library_id: str,
        library_path: Path,
        imports_folder: str = "_imports",
        managed_folder: str = "_shijhon",
        limits: ImportLimits = _DEFAULT_LIMITS,
        scan: Scan,
        native_lookup: NativeLookup,
        refresh: Refresh,
        native_song: NativeSong | None = None,
        artwork: Artwork | None = None,
        minimum: MinimumOf | None = None,
        catalog: CatalogVersions | None = None,
        catalog_audio: CatalogSongAudio | None = None,
        write_gate: Callable[[], Awaitable[None]] | None = None,
        forget: Callable[[str], None] | None = None,
    ) -> None:
        if not library_id:
            raise ImportError("invalid", "Choose a configured music library.")
        self.store, self.access, self.library_id = store, access, library_id
        self.limits, self.scan, self.native_lookup, self.refresh = (
            limits,
            scan,
            native_lookup,
            refresh,
        )
        self.native_song, self.artwork = native_song, artwork
        # The importer's minimum quality (by user ID): the quality gate (``overlap.py``)
        # and the catalog songs their files may go into; without it nothing is gated.
        self.minimum, self.catalog = minimum, catalog
        # The placeholder engine's way to put an import's audio in place of the catalog
        # song it matched (``catalog_audio.py``).
        self.catalog_audio = catalog_audio
        # Removal/restoration supplies its initiating actor's authorization for deferred
        # audio; ordinary publication always uses the importing account.
        self.audio_authorize: Callable[[str, str], Awaitable[None]] = self._audio_actor
        # Navidrome's settings checked right before a published file is replaced (keeping
        # a missing file's identity), raising when they refuse (``PlaceholderWrites``).
        self.write_gate = write_gate
        # The playback quality gate's cached facts of a song whose audio changed.
        self.forget = forget
        self.upgrades = Upgrades(self)
        # Artist lists given to files as they are published (``lists.py``; set by the
        # artist lists' worker).
        self.lists: ImportLists | None = None
        # Library writes pause for a backup's moment (``locks.Pause``; set by the app).
        self.fence: Pause | None = None
        # The library's album grouping (``navidrome/album_rule.py``; set by the app):
        # files are compared by its rule, and none is published while it pauses additions.
        self.grouping: AlbumGrouping | None = None
        self.storage = Storage(library_path, imports_folder, managed_folder)
        self.assets = AssetResolver(
            store,
            library_id=library_id,
            library_path=library_path,
            imports_folder=imports_folder,
            managed_folder=managed_folder,
        )
        # The checked root marker and root_id identify the physical storage. A local
        # mount path and admission budgets do not change that library or its folders.
        self.config_id = hashlib.sha256(
            json.dumps([library_id, imports_folder]).encode()
        ).hexdigest()
        self._locks, self._worker = KeyedLocks(), anyio.Lock()
        self._uploads: set[str] = set()
        # Catalog songs whose import audio waits: item ID -> (not before, attempts).
        self._later: dict[str, tuple[float, int]] = {}
        self._wake = anyio.Event()
        self._ready = False

    async def initialize(self) -> None:
        if self._ready:
            return
        async with self.store.transaction() as conn:
            await conn.execute(
                "INSERT OR IGNORE INTO music_import_installation VALUES (1,?)",
                [secrets.token_hex(16)],
            )
        row = await self.store.fetchone(
            "SELECT id FROM music_import_installation WHERE singleton=1"
        )
        assert row
        await anyio.to_thread.run_sync(self.storage.open, row["id"], self.library_id)
        try:
            # The verified root includes the installation, library, device/inode and
            # imports folder. Earlier budgets and local mount paths are irrelevant.
            # Keep each frozen review valid while changing its binding atomically.
            async with (
                self.store.transaction() as conn,
                conn.execute(
                    "SELECT id,config_id,fingerprint FROM music_import_jobs"
                    " WHERE library_id=? AND root_id=? AND config_id<>?",
                    [self.library_id, self.storage.root_id, self.config_id],
                ) as cursor,
            ):
                while jobs := await cursor.fetchmany(50):
                    for job in jobs:
                        fingerprint = job["fingerprint"]
                        if fingerprint and fingerprint == await self._fingerprint(
                            job["id"], conn=conn, config_id=job["config_id"]
                        ):
                            fingerprint = await self._fingerprint(job["id"], conn=conn)
                        await conn.execute(
                            "UPDATE music_import_jobs SET config_id=?,fingerprint=? WHERE id=?",
                            [self.config_id, fingerprint, job["id"]],
                        )
            # Every unfinished attempt restarts from zero. Discard its private bytes
            # before declaring it retryable, whether Stop precedes or follows restart.
            while True:
                unfinished = await self.store.fetchall(
                    "SELECT i.* FROM music_import_items i"
                    " JOIN music_import_jobs j ON j.id=i.job_id"
                    " WHERE i.state='uploading'"
                    " AND j.library_id=? AND j.root_id=? LIMIT 100",
                    [self.library_id, self.storage.root_id],
                )
                if not unfinished:
                    break
                for item in unfinished:
                    await self._discard_upload(dict(item), item["attempt"], "interrupted")
            # Copies a new review gave up before a stop: their bytes, then their rows.
            while await self._discard_copies():
                pass
            while await self._release_unpublished(pending_only=True):
                pass
            async with self.store.transaction() as conn:
                await conn.execute(
                    "UPDATE music_import_jobs SET"
                    " resume_state=state,state='paused',error='interrupted'"
                    " WHERE state IN ('checking','approved','publishing')"
                )
            self._ready = True
        except BaseException:
            self.storage.close()
            raise

    async def album_rule(self) -> AlbumRule:
        """The library's album rule (without a grouping watcher: Navidrome's default)."""
        if self.grouping is None:
            return AlbumRule.parse(DEFAULT_RULE)
        return await self.grouping.rule()

    async def adding_paused(self) -> bool:
        """Whether the library's album grouping pauses additions (asked of Navidrome now)."""
        return self.grouping is not None and bool(await self.grouping.adding_refused())

    async def aclose(self) -> None:
        # Parent cancels/joins the worker and requests before releasing this root lock.
        self._ready = False
        self.storage.close()

    async def _actor(self, owner: str, *, write: bool = True) -> None:
        try:
            actor = await self.access.authorize(owner)
            if not owner or actor.owner_id != owner or self.library_id not in actor.library_ids:
                raise ValueError
        except Exception:
            raise ImportError(
                "access", "Your current music library access could not be verified."
            ) from None
        if write:
            policy = await self.store.fetchone(
                "SELECT mode FROM collection_library_policy WHERE library_id=?", [self.library_id]
            )
            if not policy or policy["mode"] != "personal":
                raise ImportError(
                    "personal_setup_required",
                    "Finish personal library setup before importing music.",
                )
            if not self._ready:
                raise ImportError("storage", "The dedicated imports root is unavailable.")
            self.storage.check()

    async def _audio_actor(self, owner: str, job_id: str) -> None:
        await self._actor(owner)

    async def _job(self, owner: str, ident: str, *, write: bool = True) -> dict[str, Any]:
        await self._actor(owner, write=write)
        row = await self.store.fetchone(
            "SELECT * FROM music_import_jobs WHERE id=? AND owner_id=? AND library_id=?",
            [ident, owner, self.library_id],
        )
        if not row:
            raise ImportError("not_found", "This import is unavailable.")
        job = dict(row)
        if write and (job["root_id"] != self.storage.root_id or job["config_id"] != self.config_id):
            raise ImportError(
                "configuration_changed",
                "The import library or folders changed. Restore its configuration.",
            )
        return job

    async def capabilities(self, owner_id: str) -> dict[str, Any]:
        await self._actor(owner_id)
        return {
            "enabled": True,
            "ready": True,
            "formats": list(FORMATS),
            "native_rejected_formats": dict(NATIVE_REJECTED),
            "manifest_page_size": MANIFEST_PAGE_SIZE,
            "limits": asdict(self.limits),
        }

    async def asset_lookup(
        self, library_id: str, songs: Sequence[Mapping[str, Any]]
    ) -> Mapping[str, str]:
        """Trusted read-only structural bridge, including when intake is stopped."""
        return await self.assets(library_id, songs)

    async def create(self, owner_id: str, request_key: str) -> dict[str, Any]:
        _key(request_key)
        await self._actor(owner_id)
        async with self._locks.hold("admission"):
            await self._actor(owner_id)
            existing = await self.store.fetchone(
                "SELECT id FROM music_import_jobs WHERE owner_id=? AND request_key=?",
                [owner_id, request_key],
            )
            if existing:
                return await self.status(owner_id, existing["id"])
            jobs = await self.store.fetchone(
                "SELECT count(*) AS n FROM music_import_jobs WHERE owner_id=?"
                " AND state NOT IN ('done','canceled')",
                [owner_id],
            )
            if jobs and jobs["n"] >= self.limits.max_owner_jobs:
                raise ImportError("jobs_limit", "Finish or stop an existing import first.")
            ident = secrets.token_hex(16)
            await self.store.execute(
                "INSERT INTO music_import_jobs"
                "(id,owner_id,library_id,root_id,config_id,request_key,state,created)"
                " VALUES (?,?,?,?,?,?,'declaring',?)",
                [
                    ident,
                    owner_id,
                    self.library_id,
                    self.storage.root_id,
                    self.config_id,
                    request_key,
                    time.time(),
                ],
            )
        return await self.status(owner_id, ident)

    async def _capacity(self, owner: str, added: int = 0) -> None:
        # Quotas include every retained copy. Free space subtracts only future bytes:
        # unreceived items, upgrades still being made, and catalog audio not in place.
        # Committed upgrades and pinned catalog audio already occupy the filesystem.
        totals = await self.store.fetchone(
            "SELECT coalesce(sum(i.reserved_size),0) AS global_bytes,"
            "coalesce(sum(CASE WHEN j.owner_id=? THEN i.reserved_size ELSE 0 END),0) AS"
            " owner_bytes,"
            "coalesce(sum(CASE WHEN i.received_size=0 THEN i.reserved_size ELSE 0 END"
            " + CASE WHEN json_extract(nullif(i.upgrade,''),'$.phase')='carry'"
            " THEN coalesce(json_extract(i.upgrade,'$.reserved'),0) ELSE 0 END"
            " + CASE WHEN i.received_size>0 AND l.reserved>0"
            " AND NOT coalesce(p.state='delivered' AND p.import_item=i.id,0)"
            " THEN l.reserved ELSE 0 END),0) AS pending_bytes"
            " FROM music_import_items i JOIN music_import_jobs j ON j.id=i.job_id"
            " LEFT JOIN music_import_links l ON l.item_id=i.id"
            " LEFT JOIN placeholders p ON p.song_id=l.song_id",
            [owner],
        )
        assert totals
        if (
            totals["global_bytes"] + added > self.limits.max_global_bytes
            or totals["owner_bytes"] + added > self.limits.max_owner_bytes
        ):
            raise ImportError(
                "bytes_limit", "This import exceeds the reserved music storage limit."
            )
        if self.storage.free() - totals["pending_bytes"] - added < self.limits.min_free_bytes:
            raise ImportError("space", "There is not enough unreserved space for this import.")

    async def declare(
        self, owner_id: str, job_id: str, page_key: str, entries: Sequence[ManifestEntry]
    ) -> dict[str, Any]:
        _key(page_key)
        if not 1 <= len(entries) <= MANIFEST_PAGE_SIZE:
            raise ImportError("manifest_limit", "Declare at most 500 files in one page.")
        for entry in entries:
            if not isinstance(entry, ManifestEntry):
                raise ImportError("invalid", "Declare typed audio file entries.")
            _key(entry.client_key)
            _path(entry.path)
            if (
                type(entry.size) is not int
                or not 0 < entry.size <= self.limits.max_file_bytes
                or not isinstance(entry.sha256, str)
                or (entry.sha256 and not _DIGEST.fullmatch(entry.sha256))
            ):
                raise ImportError(
                    "file_limit", "Choose audio within the file size and digest limits."
                )
        if len({entry.client_key for entry in entries}) != len(entries):
            raise ImportError("conflict", "A file key is repeated in this manifest page.")
        fingerprint = hashlib.sha256(
            json.dumps(
                [asdict(entry) for entry in entries],
                sort_keys=True,
                ensure_ascii=True,
            ).encode()
        ).hexdigest()
        async with self._locks.hold("admission"):
            job = await self._job(owner_id, job_id)
            previous = await self.store.fetchone(
                "SELECT fingerprint FROM music_import_pages WHERE job_id=? AND page_key=?",
                [job_id, page_key],
            )
            if previous:
                if previous["fingerprint"] != fingerprint:
                    raise ImportError(
                        "conflict", "This manifest page key already has different files."
                    )
                return await self.status(owner_id, job_id)
            if job["state"] != "declaring":
                raise ImportError("sealed", "This import's file list is already sealed.")
            # A bounded incoming page is checked against the existing manifest in
            # small cursor pages. Keep names exact; reject ambiguity on case-folding
            # or Unicode-normalizing filesystems, and file/folder prefix conflicts.
            nodes: dict[str, tuple[str, bool]] = {}
            for entry in entries:
                for key, exact, leaf in _path_nodes(entry.path):
                    previous_node = nodes.get(key)
                    if previous_node and (previous_node != (exact, False) or leaf):
                        raise ImportError("path_collision", "File paths conflict in this import.")
                    nodes[key] = exact, leaf
            destinations = Destinations()
            async with self.store.transaction() as conn:
                cursor = await conn.execute(
                    "SELECT display_path,source_name FROM music_import_items"
                    " WHERE job_id=? AND derived_from=''",
                    [job_id],
                )
                try:
                    while page := await cursor.fetchmany(MANIFEST_PAGE_SIZE):
                        for row in page:
                            batch_prefix = "batch-" + job_id + "/"
                            if row["source_name"].startswith(batch_prefix):
                                destinations.remember(
                                    row["display_path"], row["source_name"][len(batch_prefix) :]
                                )
                            for key, exact, leaf in _path_nodes(row["display_path"]):
                                incoming = nodes.get(key)
                                if incoming and (incoming != (exact, False) or leaf):
                                    raise ImportError(
                                        "path_collision", "File paths conflict in this import."
                                    )
                finally:
                    await cursor.close()
            final_names = {
                entry.client_key: "batch-" + job_id + "/" + destinations.allocate(entry.path)
                for entry in sorted(entries, key=lambda entry: scanner_ignored_path(entry.path))
            }
            count = await self.store.fetchone(
                "SELECT count(*) AS n,coalesce(sum(expected_size),0) AS b"
                " FROM music_import_items WHERE job_id=?",
                [job_id],
            )
            assert count
            added = sum(e.size for e in entries)
            if count["n"] + len(entries) > self.limits.max_job_files or (
                count["b"] + added > self.limits.max_job_bytes
            ):
                raise ImportError(
                    "job_limit", "This import exceeds the configured files or bytes limit."
                )
            await self._capacity(owner_id, added)
            await self._actor(owner_id)
            try:
                async with self.store.transaction() as conn:
                    cursor = await conn.execute(
                        "SELECT state FROM music_import_jobs WHERE id=?", [job_id]
                    )
                    current = await cursor.fetchone()
                    if not current or current["state"] != "declaring":
                        raise ImportError("sealed", "This import's file list is already sealed.")
                    await conn.execute(
                        "INSERT INTO music_import_pages VALUES (?,?,?)",
                        [job_id, page_key, fingerprint],
                    )
                    for entry in entries:
                        asset = secrets.token_hex(16)
                        fmt = entry.path.rsplit(".", 1)[-1].lower()
                        supported = fmt in FORMATS
                        error, warnings = "", []
                        if fmt in NATIVE_REJECTED:
                            error, warnings = "native_unsupported", [NATIVE_REJECTED[fmt]]
                        elif not supported:
                            error = "unsupported"
                        await conn.execute(
                            "INSERT INTO music_import_items"
                            "(id,asset_id,job_id,client_key,display_path,expected_size,reserved_size,"
                            "expected_digest,state,staging_name,final_name,source_name,error,warnings)"
                            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            [
                                secrets.token_hex(16),
                                asset,
                                job_id,
                                entry.client_key,
                                entry.path,
                                entry.size,
                                entry.size if supported else 0,
                                entry.sha256,
                                "declared" if supported else "rejected",
                                asset + ".part",
                                final_names[entry.client_key],
                                final_names[entry.client_key],
                                error,
                                json.dumps(warnings),
                            ],
                        )
            except sqlite3.IntegrityError:
                raise ImportError("conflict", "A manifest file key was already declared.") from None
        return await self.status(owner_id, job_id)

    async def seal(self, owner_id: str, job_id: str) -> dict[str, Any]:
        async with self._locks.hold("admission"):
            job = await self._job(owner_id, job_id)
            if job["state"] == "declaring":
                count = await self.store.fetchone(
                    "SELECT 1 FROM music_import_items WHERE job_id=? LIMIT 1", [job_id]
                )
                if not count:
                    raise ImportError("empty", "Choose some audio files first.")
                await self.store.execute(
                    "UPDATE music_import_jobs SET state='uploading' WHERE id=? AND"
                    " state='declaring'",
                    [job_id],
                )
        return await self.status(owner_id, job_id)

    async def _item(self, job_id: str, item_id: str) -> dict[str, Any]:
        row = await self.store.fetchone(
            "SELECT * FROM music_import_items WHERE id=? AND job_id=?", [item_id, job_id]
        )
        if not row:
            raise ImportError("not_found", "This import file is unavailable.")
        return dict(row)

    async def receive(
        self,
        owner_id: str,
        job_id: str,
        item_id: str,
        attempt: int,
        stream: AsyncIterable[bytes],
    ) -> dict[str, Any]:
        # Admission is entirely before the first stream.__aiter__/__anext__ call.
        async with self._locks.hold("admission"):
            job = await self._job(owner_id, job_id)
            item = await self._item(job_id, item_id)
            if type(attempt) is not int or item["attempt"] != attempt:
                raise ImportError("attempt", "Refresh this import before retrying the file.")
            if item["state"] in _FINISHED:
                return await self.status(owner_id, job_id)
            if job["state"] != "uploading" or item["state"] != "declared":
                raise ImportError("state", "This file is not awaiting an upload.")
            if len(self._uploads) >= self.limits.max_uploads or item_id in self._uploads:
                raise ImportError("busy", "The upload slots are busy. Retry this file shortly.")
            await self._capacity(owner_id)
            await self._actor(owner_id)
            await self.store.execute(
                "UPDATE music_import_items SET state='uploading',error='' WHERE id=?", [item_id]
            )
            descriptor = -1
            try:
                self.storage.discard_attempt(item["staging_name"])
                descriptor = self.storage.file(item["staging_name"], create=True)
            except BaseException:
                with anyio.CancelScope(shield=True):
                    await self.store.execute(
                        "UPDATE music_import_items SET state='declared',attempt=attempt+1,"
                        "error='storage' WHERE id=?",
                        [item_id],
                    )
                raise ImportError(
                    "storage", "The private upload file could not be opened."
                ) from None
            self._uploads.add(item_id)
        error = "interrupted"
        try:
            hashed, count = hashlib.sha256(), 0
            recheck_at = time.monotonic() + UPLOAD_AUTH_SECONDS
            with anyio.fail_after(self.limits.upload_seconds):
                async for chunk in stream:
                    if not isinstance(chunk, bytes) or len(chunk) > 8 * 1024**2:
                        raise ImportError(
                            "chunk", "The upload returned an invalid or oversized chunk."
                        )
                    count += len(chunk)
                    if count > item["expected_size"]:
                        raise ImportError("size", "The file exceeds its declared size.")
                    # Native identity/grants are fresh at admission, periodically while
                    # receiving, and before accepting the file. Local stop/storage
                    # checks still run for every chunk, independent of network pacing.
                    if time.monotonic() >= recheck_at:
                        await self._job(owner_id, job_id)
                        recheck_at = time.monotonic() + UPLOAD_AUTH_SECONDS
                    state = await self.store.fetchone(
                        "SELECT state FROM music_import_jobs WHERE id=?", [job_id]
                    )
                    if not state or state["state"] != "uploading":
                        raise ImportError("stopped", "This import was stopped.")
                    if self.storage.free() < self.limits.min_free_bytes + len(chunk):
                        raise ImportError("space", "There is not enough free space to continue.")
                    view = memoryview(chunk)
                    while view:
                        written = os.write(descriptor, view)
                        view = view[written:]
                    hashed.update(chunk)
                digest = hashed.hexdigest()
                if count != item["expected_size"]:
                    raise ImportError("size", "The upload ended before the declared file size.")
                if item["expected_digest"] and digest != item["expected_digest"]:
                    raise ImportError(
                        "digest", "The file does not match its declared SHA-256 digest."
                    )
                os.fsync(descriptor)
                os.fsync(self.storage.incoming)
                current = await self._job(owner_id, job_id)
                if current["state"] != "uploading":
                    raise ImportError("stopped", "This import was stopped.")
                async with self.store.transaction() as conn:
                    cursor = await conn.execute(
                        "SELECT j.state AS job_state,i.state,i.attempt,i.expected_size,"
                        "i.reserved_size FROM music_import_items i"
                        " JOIN music_import_jobs j ON j.id=i.job_id"
                        " WHERE j.id=? AND j.owner_id=? AND j.library_id=?"
                        " AND j.root_id=? AND j.config_id=? AND i.id=?",
                        [
                            job_id,
                            owner_id,
                            self.library_id,
                            self.storage.root_id,
                            self.config_id,
                            item_id,
                        ],
                    )
                    live = await cursor.fetchone()
                    if not live or live["job_state"] != "uploading":
                        raise ImportError("stopped", "This import was stopped.")
                    if live["state"] != "uploading" or live["attempt"] != attempt:
                        raise ImportError("attempt", "The active upload attempt changed.")
                    if live["expected_size"] != count or live["reserved_size"] != count:
                        raise ImportError("reservation", "The upload reservation changed.")
                    await conn.execute(
                        "UPDATE music_import_items SET state='received',received_size=?,"
                        "digest=?,reserved_size=? WHERE id=? AND state='uploading' AND attempt=?",
                        [count, digest, count, item_id, attempt],
                    )
        except BaseException as exc:
            if isinstance(exc, ImportError):
                error = exc.code
            with anyio.CancelScope(shield=True):
                await self._discard_upload(item, attempt, error)
            if isinstance(exc, (OSError, TimeoutError)):
                raise ImportError(
                    "upload", "The upload could not finish. Retry the whole file."
                ) from None
            raise
        finally:
            os.close(descriptor)
            self._uploads.discard(item_id)
        return await self.status(owner_id, job_id)

    async def _discard_upload(self, item: dict[str, Any], attempt: int, error: str) -> None:
        """Discard only this unfinished attempt, before releasing canceled capacity.

        Inspect durable state even after an uncertain commit: a completed receive
        keeps its bytes and reservation when cancellation arrives just after COMMIT.
        """
        async with self.store.transaction() as conn:
            cursor = await conn.execute(
                "SELECT i.state,i.attempt,j.state AS job_state FROM music_import_items i"
                " JOIN music_import_jobs j ON j.id=i.job_id WHERE i.id=? AND i.job_id=?",
                [item["id"], item["job_id"]],
            )
            live = await cursor.fetchone()
            if not live or live["state"] != "uploading" or live["attempt"] != attempt:
                return
            self.storage.discard_attempt(item["staging_name"])
            await conn.execute(
                "UPDATE music_import_items SET state='declared',attempt=attempt+1,"
                "received_size=0,digest='',error=?,"
                "reserved_size=CASE WHEN ?='canceled' THEN 0 ELSE reserved_size END"
                " WHERE id=? AND state='uploading' AND attempt=?",
                [error, live["job_state"], item["id"], attempt],
            )

    async def _probe(self, item: dict[str, Any]) -> tuple[list[str], dict[str, Any]]:
        """The file's warnings and bounded facts (``facts.py``)."""
        result = await self._run_probe(item)
        warnings, facts = result["warnings"], result.get("facts", {})
        if (
            not isinstance(warnings, list)
            or any(not isinstance(w, str) for w in warnings)
            or not isinstance(facts, dict)
        ):
            raise ImportError("invalid_audio", "Audio headers or codec could not be validated.")
        return warnings, facts

    async def _cover(self, item: dict[str, Any]) -> int | None:
        """The fingerprint of a received file's embedded cover (None: none or unreadable)."""
        try:
            found = (await self._run_probe(item, "cover")).get("cover")
        except ImportError:
            return None
        return found if isinstance(found, int) else None

    async def _run_probe(self, item: dict[str, Any], mode: str = "") -> dict[str, Any]:
        descriptor = self.storage.file(item["staging_name"])
        process: anyio.abc.Process | None = None
        try:
            with anyio.fail_after(self.limits.validation_seconds):
                process = await anyio.open_process(
                    [
                        sys.executable,
                        "-m",
                        "shijhon.music_imports.probe",
                        str(descriptor),
                        item["display_path"].rsplit(".", 1)[-1].lower(),
                        *([mode] if mode else []),
                    ],
                    pass_fds=(descriptor,),
                    start_new_session=True,
                    stderr=-3,
                )
                assert process.stdout
                output = bytearray()
                try:
                    while True:
                        output.extend(await process.stdout.receive(4096))
                        if len(output) > 64 * 1024:
                            raise ValueError
                except anyio.EndOfStream:
                    pass
                if await process.wait() != 0:
                    raise ValueError
                result = json.loads(output)
                if not isinstance(result, dict):
                    raise ValueError
                return result
        except (ValueError, KeyError, TimeoutError):
            raise ImportError(
                "invalid_audio", "Audio headers or codec could not be validated."
            ) from None
        finally:
            os.close(descriptor)
            if process:
                with anyio.CancelScope(shield=True):
                    # Include ffprobe even if the parent died on a resource limit.
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    await process.aclose()

    async def _verify(self, item: dict[str, Any], *, final: bool = False) -> None:
        await anyio.to_thread.run_sync(
            lambda: self.storage.verify(
                item["final_name"] if final else item["staging_name"],
                item["expected_size"],
                item["digest"],
                final=final,
            )
        )

    async def review(
        self, owner_id: str, job_id: str, *, exclude: Sequence[str] = ()
    ) -> dict[str, Any]:
        """Queue bounded private checking. No parser/hash work runs in this request."""
        if len(exclude) > self.limits.max_job_files or len(set(exclude)) != len(exclude):
            raise ImportError("invalid", "Choose a bounded set of files to exclude.")
        for item_id in exclude:
            _key(item_id)
        async with self._locks.hold(job_id):
            job = await self._job(owner_id, job_id)
            if job["state"] not in ("uploading", "review", "checking"):
                raise ImportError("state", "Finish the uploads before reviewing this import.")
            pending = await self.store.fetchone(
                "SELECT 1 FROM music_import_items WHERE job_id=?"
                " AND state IN ('declared','uploading') LIMIT 1",
                [job_id],
            )
            if pending:
                raise ImportError("unfinished", "Finish or retry unfinished files before review.")
            if job["state"] == "checking":
                current_exclusions = await self.store.fetchall(
                    "SELECT id FROM music_import_items WHERE job_id=? AND review_excluded=1",
                    [job_id],
                )
                if {row["id"] for row in current_exclusions} == set(exclude):
                    return await self.status(owner_id, job_id)
            async with self.store.transaction() as conn:
                await self._reset_overlap(conn, job_id)
                await conn.execute(
                    "UPDATE music_import_items SET review_excluded=0 WHERE job_id=?", [job_id]
                )
                await conn.executemany(
                    "UPDATE music_import_items SET review_excluded=1 WHERE job_id=? AND id=?",
                    [(job_id, ident) for ident in exclude],
                )
                cursor = await conn.execute(
                    "SELECT count(*) AS n FROM music_import_items"
                    " WHERE job_id=? AND review_excluded=1",
                    [job_id],
                )
                found = await cursor.fetchone()
                if not found or found["n"] != len(exclude):
                    raise ImportError("invalid", "An excluded file is not part of this import.")
                await conn.execute(
                    "UPDATE music_import_items SET state='received' WHERE job_id=?"
                    " AND state IN ('eligible','excluded')",
                    [job_id],
                )
                await conn.execute(
                    "UPDATE music_import_jobs SET state='checking',error='' WHERE id=?"
                    " AND state IN ('uploading','review','checking')",
                    [job_id],
                )
            await self._discard_reset(job_id)
            self._wake.set()
        return await self.status(owner_id, job_id)

    async def _checking(self, owner: str, job_id: str) -> dict[str, Any]:
        job = await self._job(owner, job_id)
        if job["state"] != "checking":
            raise ImportError("stopped", "This import is no longer awaiting private review.")
        return job

    async def _check_one(self, job: dict[str, Any]) -> None:
        owner, job_id = job["owner_id"], job["id"]
        await self._checking(owner, job_id)
        # Copies an earlier review gave up go before any copy is made again.
        while await self._discard_copies(job_id):
            pass
        # Files checked before the review compared files with the library have no facts:
        # they are read again.
        await self.store.execute(
            "UPDATE music_import_items SET state='received' WHERE job_id=? AND state='eligible'"
            " AND derived_from='' AND facts=''",
            [job_id],
        )
        row = await self.store.fetchone(
            "SELECT * FROM music_import_items WHERE job_id=? AND state='received'"
            " ORDER BY id LIMIT 1",
            [job_id],
        )
        if row:
            item = dict(row)
            warnings: list[str] = []
            facts: dict[str, Any] = {}
            error = ""
            try:
                await self._verify(item)
                warnings, facts = await self._probe(item)
                if _keep_files(item):
                    facts["keep_files"] = True  # the person's choice survives a new check
                state = "excluded" if item["review_excluded"] else "eligible"
            except (ImportError, OSError) as exc:
                state = "rejected"
                error = exc.code if isinstance(exc, ImportError) else "changed"
            await self._checking(owner, job_id)
            await self.store.execute(
                "UPDATE music_import_items SET state=?,warnings=?,error=?,facts=?,outcome='',"
                "match='' WHERE id=?",
                [state, json.dumps(warnings), error, json.dumps(facts), item["id"]],
            )
        pending = await self.store.fetchone(
            "SELECT 1 FROM music_import_items WHERE job_id=? AND state='received' LIMIT 1", [job_id]
        )
        if pending:
            return
        # Every file is checked: compare them with the library once, then make the
        # copies that join existing albums one per tick, then freeze the review.
        unclassified = await self.store.fetchone(
            "SELECT 1 FROM music_import_items WHERE job_id=? AND state='eligible'"
            " AND outcome='' AND derived_from='' LIMIT 1",
            [job_id],
        )
        if unclassified:
            await self._classify(job)
        copying = await self.store.fetchone(
            "SELECT * FROM music_import_items WHERE job_id=? AND state='copying'"
            " ORDER BY id LIMIT 1",
            [job_id],
        )
        if copying:
            await self._copy(job, dict(copying))
            more = await self.store.fetchone(
                "SELECT 1 FROM music_import_items WHERE job_id=? AND state='copying' LIMIT 1",
                [job_id],
            )
            if more:
                return
        fingerprint = await self._fingerprint(job_id)
        await self._checking(owner, job_id)
        await self.store.execute(
            "UPDATE music_import_jobs SET state='review',"
            "revision=revision+CASE WHEN fingerprint<>? THEN 1 ELSE 0 END,"
            "fingerprint=?,approved_revision=NULL,approval_key=NULL,approved_at=NULL,error=''"
            " WHERE id=? AND state='checking'",
            [fingerprint, fingerprint, job_id],
        )

    # --- music the library already has (``overlap.py``) -------------------------------

    async def _library(self, names: set[str], *, without: set[str]) -> list[LibrarySong]:
        """Present songs of the albums named like ``names`` (folded), from the shared
        structural index, in bounded pages, except the songs ``without`` (track keys).
        Catalog songs Shijhon added are marked."""
        found: list[LibrarySong] = []
        after = 0
        while names:
            # The names alone: a song's metadata is read only if its album is among them.
            rows = await self.store.fetchall(
                "SELECT rowid,album,track_key FROM collection_tracks WHERE library_id=?"
                " AND present=1 AND rowid>? ORDER BY rowid LIMIT 5000",
                [self.library_id, after],
            )
            if not rows:
                break
            after = rows[-1]["rowid"]

            def named(page: Sequence[Any]) -> list[int]:
                return [
                    int(r["rowid"])
                    for r in page
                    if fold(r["album"]) in names and r["track_key"] not in without
                ]

            wanted = await anyio.to_thread.run_sync(named, rows)
            if not wanted:
                continue
            kept = [
                dict(row)
                for row in await self.store.fetchall(
                    "SELECT rowid,song_id,track_key,album_id,title,album,artist,year,duration,"
                    "original,metadata FROM collection_tracks WHERE rowid IN"
                    " (SELECT value FROM json_each(?)) AND present=1 ORDER BY rowid",
                    [json.dumps(wanted)],
                )
            ]
            placeholders = {
                r["song_id"]
                for r in await self.store.fetchall(
                    "SELECT song_id FROM placeholders WHERE song_id IN"
                    " (SELECT value FROM json_each(?))",
                    [json.dumps([r["song_id"] for r in kept])],
                )
            }
            for row in kept:
                try:
                    metadata = json.loads(row["metadata"] or "{}")
                except ValueError:
                    metadata = {}
                catalog = row["song_id"] in placeholders or not row["original"]
                found.append(LibrarySong.of_index(row, metadata, placeholder=catalog))
        return found

    async def _own_tracks(self, job_id: str) -> set[str]:
        """The library songs this import published itself (its own files and copies, by
        their import aliases): the review compares a file with the rest of the library."""
        rows = await self.store.fetchall(
            "SELECT a.track_key FROM music_import_items i JOIN collection_track_aliases a"
            " ON a.library_id=? AND a.alias='import:'||i.asset_id WHERE i.job_id=?"
            " UNION SELECT t.track_key FROM music_import_items i JOIN collection_tracks t"
            " ON t.library_id=? AND t.song_id=i.song_id WHERE i.job_id=? AND i.song_id<>''",
            [self.library_id, job_id, self.library_id, job_id],
        )
        return {str(r["track_key"]) for r in rows}

    async def _imported(self, job_id: str, digests: Sequence[str]) -> dict[str, LibrarySong]:
        """Earlier imports' present songs by the exact digest of their published bytes,
        while that published file still holds them (``Storage.holds``: the retained file,
        or one of the same size and digest put in its place). Evidence that cannot be told
        either way stops the import (``identity``): never published on it."""
        if not digests:
            return {}
        rows = await self.store.fetchall(
            "SELECT i.digest,i.final_name,i.staging_name,i.expected_size,t.song_id,t.track_key,"
            "t.album_id,t.title,t.album,t.artist,t.year,t.duration,t.original,t.metadata"
            " FROM music_import_items i JOIN music_import_jobs j ON j.id=i.job_id"
            " JOIN collection_tracks t ON t.library_id=j.library_id AND t.song_id=i.song_id"
            " AND t.present=1 WHERE j.library_id=? AND j.root_id=? AND i.state='complete'"
            " AND i.job_id<>? AND i.digest IN (SELECT value FROM json_each(?))",
            [self.library_id, self.storage.root_id, job_id, json.dumps(sorted(set(digests)))],
        )
        # A file published as a copy with its artist lists (``lists.py``) is found by the
        # digest of the file it was made from too (its received original, say).
        listed = await self.store.fetchall(
            "SELECT a.sha_before AS digest,i.final_name,i.staging_name,i.expected_size,"
            "i.digest AS held_digest,t.song_id,t.track_key,t.album_id,t.title,t.album,"
            "t.artist,t.year,t.duration,t.original,t.metadata"
            " FROM artist_lists a JOIN music_import_items i ON i.id=a.item_id"
            " JOIN music_import_jobs j ON j.id=i.job_id"
            " JOIN collection_tracks t ON t.library_id=j.library_id AND t.song_id=i.song_id"
            " AND t.present=1 WHERE a.kind='import' AND a.state='written'"
            " AND a.staging_after=i.staging_name AND j.library_id=? AND j.root_id=?"
            " AND i.state='complete' AND i.job_id<>?"
            " AND a.sha_before IN (SELECT value FROM json_each(?))",
            [self.library_id, self.storage.root_id, job_id, json.dumps(sorted(set(digests)))],
        )
        evidence: list[dict[str, Any]] = [
            *(dict(r, held=r["digest"]) for r in rows),
            *(dict(r, held=r["held_digest"]) for r in listed),
        ]
        found: dict[str, LibrarySong] = {}
        untold: dict[str, ImportError] = {}
        for row in evidence:
            if row["digest"] in found:
                continue
            try:
                held = await anyio.to_thread.run_sync(
                    self.storage.holds,
                    row["final_name"],
                    row["staging_name"],
                    row["expected_size"],
                    row["held"],
                )
            except ImportError as exc:
                if exc.code != "identity":
                    raise
                untold.setdefault(row["digest"], exc)
                continue
            if not held:
                continue
            try:
                metadata = json.loads(row["metadata"] or "{}")
            except ValueError:
                metadata = {}
            found[row["digest"]] = LibrarySong.of_index(row, metadata, placeholder=False)
        for digest, error in untold.items():
            if digest not in found:  # (another import's file holding them will do)
                raise error
        return found

    async def _album_tags(self, owner: str, album: LibraryAlbum) -> Tags | None:
        """The album-level tags of one of the album's files, as Navidrome reads them (the
        importing caller's native read gives its path). None when none can be read."""
        if self.native_song is None:
            return None
        for song in album.songs[:3]:
            try:
                row = await self.native_song(owner, self.library_id, song.song_id)
                path = row.get("path")
                if (
                    not isinstance(path, str)
                    or not path
                    or path.startswith("/")
                    or ".." in path.split("/")
                ):
                    continue
                return await anyio.to_thread.run_sync(
                    tagmap.album_tags_at, self.storage.library / path
                )
            except Exception:  # noqa: S112 - an unreadable existing file: try the next one
                continue
        return None

    async def _covers_differ(
        self,
        owner: str,
        items: Sequence[Incoming],
        other: LibraryAlbum | Sequence[Incoming],
        seen: dict[str, int | None],
    ) -> bool | None:
        """Whether the covers of incoming files and of another album clearly differ: a
        library album's (a song's own picture, read by the importing caller) or other
        incoming files'. ``seen``: fingerprints already worked out in this comparison."""

        async def incoming(group: Sequence[Incoming]) -> int | None:
            pictured = next((i for i in group if i.facts.get("picture")), None)
            if pictured is None:
                return None
            if pictured.id not in seen:
                row = await self.store.fetchone(
                    "SELECT * FROM music_import_items WHERE id=?", [pictured.id]
                )
                seen[pictured.id] = await self._cover(dict(row)) if row else None
            return seen[pictured.id]

        if isinstance(other, LibraryAlbum):
            if self.artwork is None or not other.cover:
                return None
            mine = await incoming(items)
            if mine is None:
                return None
            if "cover:" + other.cover not in seen:
                try:
                    data, _ = await self.artwork(owner, self.library_id, other.cover)
                except Exception:  # no cover answer: cannot tell
                    seen["cover:" + other.cover] = None
                else:
                    seen["cover:" + other.cover] = await covers.fingerprint(data)
            return covers.differ(mine, seen["cover:" + other.cover])
        mine = await incoming(items)
        return covers.differ(mine, await incoming(other)) if mine is not None else None

    async def _context(
        self, job_id: str, rows: Sequence[Mapping[str, Any]]
    ) -> list[dict[str, Any]]:
        """The files of this import a decision about ``rows`` is made among: every file
        the review compared (also those already published or linked) named like them, as
        the review compared them together."""
        names = {fold(str(_facts(r).get("album") or "")) for r in rows} - {""}
        wanted = {r["id"] for r in rows}
        found: list[dict[str, Any]] = []
        cursor = ""
        while True:
            page = await self.store.fetchall(
                "SELECT id,facts,digest,distinct_song FROM music_import_items WHERE job_id=?"
                " AND derived_from='' AND id>? AND state NOT IN"
                " ('declared','uploading','received','rejected','excluded') ORDER BY id LIMIT 500",
                [job_id, cursor],
            )
            if not page:
                break
            cursor = page[-1]["id"]
            found.extend(
                dict(r)
                for r in page
                if r["id"] in wanted or fold(str(_facts(dict(r)).get("album") or "")) in names
            )
        return found

    async def _decide(
        self,
        owner: str,
        job_id: str,
        rows: Sequence[Mapping[str, Any]],
        *,
        gate: bool = True,
    ) -> dict[str, Decision]:
        """The review's decisions (``overlap.py``) for ``rows`` - files of this import -
        against the library as a completed caller-owned refresh shows it now, without the
        songs this import published itself."""
        incoming = []
        for row in rows:
            facts = _facts(row)
            incoming.append(Incoming(row["id"], facts, row["digest"], bool(row["distinct_song"])))
        names = {fold(i.album) for i in incoming if fold(i.album)}
        if names:
            # Albums are compared with the library as it is now, also with music added to
            # the folder since the last refresh. (A file without an album name is only
            # ever linked to exactly its bytes, an import whose receipt the index has.)
            try:
                await self.refresh(owner, self.library_id)
            except CollectionError:
                raise ImportError(
                    "access", "The library could not be read with your access. Sign in again."
                ) from None
        library = await self._library(names, without=await self._own_tracks(job_id))
        imported = await self._imported(job_id, [i.digest for i in incoming if i.digest])
        seen: dict[str, int | None] = {}

        async def differ(
            items: Sequence[Incoming], other: LibraryAlbum | Sequence[Incoming]
        ) -> bool | None:
            return await self._covers_differ(owner, items, other, seen)

        async def tags(album: LibraryAlbum) -> Tags | None:
            return await self._album_tags(owner, album)

        minimum = await self.minimum(owner) if gate and self.minimum is not None else None
        return await classify(
            incoming,
            library,
            imported=imported,
            covers_differ=differ,
            album_tags=tags,
            minimum=minimum,
            catalog=self.catalog.find if self.catalog is not None else None,
            rule=await self.album_rule(),
        )

    async def _classify(self, job: dict[str, Any]) -> None:
        """Decide what every checked file does (``overlap.py``), before the review. Files
        an earlier approval already published or linked are compared too (as the review
        compared them) but keep what they are."""
        owner, job_id = job["owner_id"], job["id"]
        rows = await self.store.fetchall(
            "SELECT id,facts,digest,distinct_song FROM music_import_items WHERE job_id=?"
            " AND state='eligible' AND derived_from='' ORDER BY id",
            [job_id],
        )
        context = await self._context(job_id, [dict(r) for r in rows])
        decisions = await self._decide(owner, job_id, context)
        await self._checking(owner, job_id)
        async with self.store.transaction() as conn:
            for row in rows:
                decision = decisions.get(row["id"]) or Decision(NEW)
                evidence = decision.evidence(Incoming(row["id"], _facts(dict(row))))
                await conn.execute(
                    "UPDATE music_import_items SET outcome=?,match=?,state=?"
                    " WHERE id=? AND state='eligible'",
                    [decision.outcome, json.dumps(evidence), _state_of(decision), row["id"]],
                )

    async def _copy_source(self, owner: str, match: Mapping[str, Any]) -> tuple[Tags | None, str]:
        source = str(match.get("tags_from") or "")
        if source.startswith("album:"):
            rows = await self.store.fetchall(
                "SELECT song_id,track_key,album_id,title,album,artist,year,duration,original,"
                "metadata FROM collection_tracks WHERE library_id=? AND album_id=? AND present=1"
                " ORDER BY original DESC,song_id LIMIT 3",
                [self.library_id, source[len("album:") :]],
            )
            songs = tuple(
                LibrarySong.of_index(dict(r), json.loads(r["metadata"] or "{}"), placeholder=False)
                for r in rows
            )
            if not songs:
                return None, ""
            album = LibraryAlbum(songs[0].album_id, songs)
            return await self._album_tags(owner, album), album.artist
        if source.startswith("item:"):
            row = await self.store.fetchone(
                "SELECT facts FROM music_import_items WHERE id=?", [source[len("item:") :]]
            )
            facts = _facts(dict(row)) if row else {}
            tags = facts.get("album_tags")
            if isinstance(tags, dict) and tags:
                return tags, album_artist(tags, first_track_artist(facts))
        return None, ""

    async def _copy(self, job: dict[str, Any], item: dict[str, Any]) -> None:
        """Make one copy carrying an existing album's tags; the received original stays
        unchanged. A copy that cannot be made holds the file back (reviewable). The copy
        is recorded, with its reservation, before its bytes are written (``_plan_copy``):
        whatever stops it, its bytes are found and deleted (``_discard_copies``)."""
        owner, job_id = job["owner_id"], job["id"]
        match = json.loads(item["match"] or "{}")
        tags, artist = await self._copy_source(owner, match)
        result: dict[str, Any] | None = None
        planned: tuple[str, str] | None = None
        if tags is not None:
            try:
                await self._verify(item)
                async with self._locks.hold("admission"):
                    await self._capacity(owner, item["expected_size"] + COPY_SLACK)
                    planned = await self._plan_copy(job, item)
                result = await self._retag(item, planned[1], tags, artist)
            except ImportError as exc:
                if exc.code not in ("bytes_limit", "space", "invalid_audio"):
                    raise
                result = None
        await self._checking(owner, job_id)
        if result is None:
            # (Its bytes, if any, then its record.)
            while await self._discard_copies(job_id):
                pass
            match["reason"] = (
                "Not added: Shijhon could not give this file the album's details, and on its"
                " own it would show as a second album of that name."
            )
            await self.store.execute(
                "UPDATE music_import_items SET state='skipped',outcome=?,match=?"
                " WHERE id=? AND state='copying'",
                [HELD, json.dumps(match), item["id"]],
            )
            return
        assert planned is not None
        async with self.store.transaction() as conn:
            cursor = await conn.execute("SELECT state FROM music_import_jobs WHERE id=?", [job_id])
            current = await cursor.fetchone()
            if not current or current["state"] != "checking":
                raise ImportError("stopped", "This import is no longer awaiting private review.")
            await self._copied(conn, item, planned[0], result)

    async def _plan_copy(self, job: dict[str, Any], item: dict[str, Any]) -> tuple[str, str]:
        """Record the copy about to be made of ``item`` before any of its bytes exist: a
        row of its own, ``discarding`` - never shown, counted or published - with its
        private name and a reservation of the original's size and ``COPY_SLACK``, until
        the copy is complete (``_copied``). Startup, the idle worker and the next check of
        the import delete the bytes of such a row, and then the row (``_discard_copies``),
        whatever stopped the copy or reviewed the import again meanwhile. Returns the
        row's ID and the copy's private name."""
        ident, token = secrets.token_hex(16), secrets.token_hex(16)
        async with self.store.transaction() as conn:
            cursor = await conn.execute(
                "SELECT state FROM music_import_jobs WHERE id=?", [job["id"]]
            )
            current = await cursor.fetchone()
            if not current or current["state"] != "checking":
                raise ImportError("stopped", "This import is no longer awaiting private review.")
            await conn.execute(
                "INSERT INTO music_import_items"
                "(id,asset_id,job_id,client_key,display_path,expected_size,reserved_size,"
                "state,received_size,digest,staging_name,final_name,facts,outcome,match,"
                "derived_from) VALUES (?,?,?,?,?,?,?,'discarding',0,'',?,?,?,?,?,?)",
                [
                    ident,
                    token,
                    job["id"],
                    "copy." + item["id"],
                    item["display_path"],
                    item["expected_size"],
                    item["expected_size"] + COPY_SLACK,
                    token + ".part",
                    "batch-" + job["id"] + "/.discarded/" + ident,
                    item["facts"],
                    COPY,
                    item["match"],
                    item["id"],
                ],
            )
        return ident, token + ".part"

    async def _copied(
        self, conn: Any, item: dict[str, Any], copy_id: str, result: Mapping[str, Any]
    ) -> None:
        """The copy recorded by ``_plan_copy`` is complete (in the caller's transaction):
        it takes the selected path, reserving its own size, and the original keeps its
        bytes under a receipt name that is never published."""
        cursor = await conn.execute(
            "UPDATE music_import_items SET state='joined',final_name=?"
            " WHERE id=? AND state='copying'",
            ["batch-" + item["job_id"] + "/.received/" + item["id"], item["id"]],
        )
        if cursor.rowcount != 1:
            raise ImportError("stopped", "This import is no longer awaiting private review.")
        cursor = await conn.execute(
            "UPDATE music_import_items SET state='eligible',expected_size=?,reserved_size=?,"
            "received_size=?,digest=?,final_name=? WHERE id=? AND state='discarding'",
            [
                result["size"],
                result["size"],
                result["size"],
                result["sha256"],
                item["final_name"],
                copy_id,
            ],
        )
        if cursor.rowcount != 1:
            raise ImportError("stopped", "This import is no longer awaiting private review.")

    async def _retag(
        self, item: dict[str, Any], name: str, tags: Tags, artist: str
    ) -> dict[str, Any] | None:
        source = self.storage.file(item["staging_name"])
        target = -1
        process: anyio.abc.Process | None = None
        try:
            target = self.storage.copy_target(name)
            with anyio.fail_after(
                self.limits.validation_seconds * 4 + item["expected_size"] / (1024 * 1024)
            ):
                process = await anyio.open_process(
                    [sys.executable, "-m", "shijhon.music_imports.retag", str(source), str(target)],
                    pass_fds=(source, target),
                    start_new_session=True,
                    stderr=-3,
                )
                assert process.stdin and process.stdout
                await process.stdin.send(
                    json.dumps(
                        {
                            "tags": {k: list(v) for k, v in tags.items()},
                            "artist": artist,
                            "suffix": item["display_path"].rsplit(".", 1)[-1].lower(),
                        }
                    ).encode()[: 256 * 1024]
                )
                await process.stdin.aclose()
                output = bytearray()
                try:
                    while True:
                        output.extend(await process.stdout.receive(1024))
                        if len(output) > 4096:
                            raise ValueError
                except anyio.EndOfStream:
                    pass
                if await process.wait() != 0:
                    return None
                result = json.loads(output)
                if (
                    not isinstance(result, dict)
                    or type(result.get("size")) is not int
                    or not 0 < result["size"] <= self.limits.max_file_bytes + COPY_SLACK
                    or not _DIGEST.fullmatch(str(result.get("sha256")))
                ):
                    return None
            os.fsync(self.storage.incoming)
            await anyio.to_thread.run_sync(
                lambda: self.storage.verify(name, result["size"], result["sha256"])
            )
            return result
        except (ValueError, TimeoutError, OSError):
            return None
        finally:
            os.close(source)
            if target >= 0:
                os.close(target)
            if process:
                with anyio.CancelScope(shield=True):
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    await process.aclose()

    async def _reset_overlap(self, conn: Any, job_id: str) -> None:
        """Undo a review's decisions before reviewing again: its copies go, retained
        originals take their selected path back. Nothing an approval already placed,
        published or linked changes (a copy being placed keeps its original). A copy's row
        is kept, with its reservation, as ``discarding`` until its bytes are deleted
        (``_discard_reset``); a copy still being made has such a row already
        (``_plan_copy``)."""
        unplaced = (
            " AND NOT EXISTS(SELECT 1 FROM music_import_items d WHERE d.job_id=? AND"
            " d.derived_from=music_import_items.id AND d.state IN ('placing','placed','complete'))"
        )
        # (Out of the way of the original's path and of a new copy's receipt names.)
        await conn.execute(
            "UPDATE music_import_items SET state='discarding',"
            "final_name='batch-'||job_id||'/.discarded/'||id"
            " WHERE job_id=? AND derived_from<>'' AND state='eligible'",
            [job_id],
        )
        await conn.execute(
            "UPDATE music_import_items SET final_name=source_name"  # noqa: S608
            " WHERE job_id=? AND state='joined'" + unplaced,
            [job_id, job_id],
        )
        await conn.execute(
            "UPDATE music_import_items SET state='eligible',outcome='',match=''"  # noqa: S608
            " WHERE job_id=? AND derived_from='' AND state IN"
            " ('eligible','matched','skipped','copying','joined','catalog')" + unplaced,
            [job_id, job_id],
        )

    async def _discard_reset(self, job_id: str) -> None:
        """After a review's decisions were undone (``_reset_overlap``): the copies' bytes
        go."""
        while await self._discard_copies(job_id):
            pass

    async def _discard_copies(self, job_id: str | None = None) -> bool:
        """Copies a new review gave up, or a stop left unfinished (``discarding``): each
        one's private bytes are deleted, and the deletion synced, before its row - and with
        it its reservation - goes. Repeated after an interruption: at the start, when the
        worker is idle and before the import is checked again (``job_id``: only its
        copies). A copy is only made within the worker's tick, holding its import's lock,
        which each of these holds too (or comes before the worker): never one being made.
        True when there was any."""
        if job_id is not None:
            rows = await self.store.fetchall(
                "SELECT id,staging_name FROM music_import_items WHERE job_id=?"
                " AND state='discarding' ORDER BY id LIMIT 500",
                [job_id],
            )
        else:
            rows = await self.store.fetchall(
                "SELECT i.id,i.staging_name FROM music_import_items i"
                " JOIN music_import_jobs j ON j.id=i.job_id WHERE j.library_id=? AND j.root_id=?"
                " AND i.state='discarding' ORDER BY i.id LIMIT 500",
                [self.library_id, self.storage.root_id],
            )
        for row in rows:
            await anyio.to_thread.run_sync(self.storage.discard_attempt, row["staging_name"])
            await self._discard_listed(row["id"], row["staging_name"])  # (its list's original)
            await self._discard_pending_copy(row["id"])
            await self.store.execute(
                "DELETE FROM music_import_items WHERE id=? AND state='discarding'", [row["id"]]
            )
        return bool(rows)

    async def distinct(
        self, owner_id: str, job_id: str, item_id: str, *, value: bool = True
    ) -> dict[str, Any]:
        """ "Not the same song": this file is never linked to a song the library has; it
        is published like a song its album lacks (``overlap.py``); ``value=False`` takes
        that back. The review runs its comparison again and gets a new revision. A held
        file has no such choice: it would make a second album of its name."""
        _key(item_id)
        if type(value) is not bool:
            raise ImportError("invalid", "Choose whether this file is a different song.")
        async with self._locks.hold(job_id):
            job = await self._job(owner_id, job_id)
            if job["state"] not in ("review", "checking") or job["approved_revision"] is not None:
                raise ImportError("state", "Change matches only while reviewing this import.")
            item = await self._item(job_id, item_id)
            if item["derived_from"] or item["state"] not in ("eligible", *_RECLASSIFIED):
                raise ImportError("state", "This file has no match to change.")
            if value and item["outcome"] == HELD and not item["distinct_song"]:
                raise ImportError(
                    "state",
                    "This file cannot be added: it would show as a second album of its name.",
                )
            async with self.store.transaction() as conn:
                await conn.execute(
                    "UPDATE music_import_items SET distinct_song=? WHERE id=?",
                    [int(value), item_id],
                )
                await self._reset_overlap(conn, job_id)
                await conn.execute(
                    "UPDATE music_import_jobs SET state='checking',error='' WHERE id=?"
                    " AND state IN ('review','checking')",
                    [job_id],
                )
            await self._discard_reset(job_id)
            self._wake.set()
        return await self.status(owner_id, job_id)

    async def keep_files(
        self, owner_id: str, job_id: str, item_id: str, *, value: bool = True
    ) -> dict[str, Any]:
        """ "Add my files anyway": the album of this file is published as it would have
        been, below the person's minimum quality or not; ``value=False`` takes that back
        (every file of the album). The review runs its comparison again."""
        _key(item_id)
        if type(value) is not bool:
            raise ImportError("invalid", "Choose whether to add your files anyway.")
        async with self._locks.hold(job_id):
            job = await self._job(owner_id, job_id)
            if job["state"] not in ("review", "checking") or job["approved_revision"] is not None:
                raise ImportError("state", "Change this only while reviewing this import.")
            item = await self._item(job_id, item_id)
            if item["derived_from"] or item["state"] not in ("eligible", *_RECLASSIFIED):
                raise ImportError("state", "This file has no quality choice to change.")
            album = _album_of_facts(item)
            async with self.store.transaction() as conn:
                cursor = await conn.execute(
                    "SELECT id,facts FROM music_import_items WHERE job_id=? AND derived_from=''",
                    [job_id],
                )
                for row in await cursor.fetchall():
                    if row["id"] != item_id and (
                        album is None or _album_of_facts(dict(row)) != album
                    ):
                        continue  # the choice is the album's: every file of it
                    facts = _facts(dict(row))
                    if value:
                        facts["keep_files"] = True
                    else:
                        facts.pop("keep_files", None)
                    await conn.execute(
                        "UPDATE music_import_items SET facts=? WHERE id=?",
                        [json.dumps(facts), row["id"]],
                    )
                await self._reset_overlap(conn, job_id)
                await conn.execute(
                    "UPDATE music_import_jobs SET state='checking',error='' WHERE id=?"
                    " AND state IN ('review','checking')",
                    [job_id],
                )
            await self._discard_reset(job_id)
            self._wake.set()
        return await self.status(owner_id, job_id)

    async def check_again(self, owner_id: str, job_id: str) -> dict[str, Any]:
        """Compare the reviewed files with the library and the catalog again (after the
        catalog could not be reached, say). Nothing is uploaded or checked again."""
        async with self._locks.hold(job_id):
            job = await self._job(owner_id, job_id)
            if job["state"] not in ("review", "checking") or job["approved_revision"] is not None:
                raise ImportError("state", "Check again only while reviewing this import.")
            async with self.store.transaction() as conn:
                await self._reset_overlap(conn, job_id)
                await conn.execute(
                    "UPDATE music_import_jobs SET state='checking',error='' WHERE id=?"
                    " AND state IN ('review','checking')",
                    [job_id],
                )
            await self._discard_reset(job_id)
            self._wake.set()
        return await self.status(owner_id, job_id)

    async def _fingerprint(
        self, job_id: str, *, conn: aiosqlite.Connection | None = None, config_id: str | None = None
    ) -> str:
        hashed = hashlib.sha256()
        hashed.update((self.config_id if config_id is None else config_id).encode())
        cursor = ""
        while True:
            query = (
                "SELECT id,asset_id,expected_size,digest,final_name,state,warnings,outcome,"
                "match,distinct_song,derived_from,"
                "coalesce(json_extract(CASE WHEN json_valid(facts) THEN facts END,"
                "'$.keep_files'),0) AS keep_files"
                " FROM music_import_items WHERE job_id=? AND id>? AND state<>'discarding'"
                " ORDER BY id LIMIT 500"
            )
            if conn is None:
                rows = await self.store.fetchall(query, [job_id, cursor])
            else:
                async with conn.execute(query, [job_id, cursor]) as page:
                    rows = list(await page.fetchall())
            if not rows:
                break
            for row in rows:
                hashed.update(json.dumps(list(row), separators=(",", ":")).encode())
                cursor = row["id"]
        return hashed.hexdigest()

    async def approve(
        self, owner_id: str, job_id: str, revision: int, request_key: str
    ) -> dict[str, Any]:
        _key(request_key)
        async with self._locks.hold(job_id):
            job = await self._job(owner_id, job_id)
            if job["approved_revision"] is not None:
                if job["approved_revision"] != revision or job["approval_key"] != request_key:
                    raise ImportError("conflict", "This import already has a different approval.")
                return await self.status(owner_id, job_id)
            if job["state"] != "review" or job["revision"] != revision:
                raise ImportError("revision", "Review the current file list before approving it.")
            legacy = await self.store.fetchone(
                "SELECT 1 FROM music_import_items WHERE job_id=? AND state='eligible'"
                " AND derived_from='' AND facts='' LIMIT 1",
                [job_id],
            )
            if legacy:
                # Approved files without facts or a decision: checked again.
                await self.store.execute(
                    "UPDATE music_import_jobs SET state='checking',error='' WHERE id=?"
                    " AND state='review'",
                    [job_id],
                )
                self._wake.set()
                raise ImportError("revision", "The reviewed file list changed. Review it again.")
            if await self._fingerprint(job_id) != job["fingerprint"]:
                raise ImportError("revision", "The reviewed file list changed. Review it again.")
            eligible = await self.store.fetchone(
                "SELECT 1 FROM music_import_items WHERE job_id=?"
                " AND state IN ('eligible','matched','catalog') LIMIT 1",
                [job_id],
            )
            if not eligible:
                raise ImportError("empty", "There are no eligible audio files to import.")
            current = await self._job(owner_id, job_id)
            if current["state"] != "review":
                raise ImportError("stopped", "This import was stopped.")
            await self.store.execute(
                "UPDATE music_import_jobs SET state='approved',approved_revision=revision,"
                "approval_key=?,approved_at=?,error='' WHERE id=? AND state='review'",
                [request_key, time.time(), job_id],
            )
            self._wake.set()
        return await self.status(owner_id, job_id)

    async def status(
        self,
        owner_id: str,
        job_id: str,
        *,
        offset: int = 0,
        limit: int = 100,
        problems_only: bool = False,
        overlap_only: bool = False,
    ) -> dict[str, Any]:
        """Counts and one page of the received files. ``problems_only``: files that cannot
        be imported, are skipped or need a look; ``overlap_only``: files the library
        already had or that join one of its albums (the report of what was not added and
        why). A published copy is shown on its original's row."""
        await self._job(owner_id, job_id, write=False)
        if (
            type(offset) is not int
            or type(limit) is not int
            or type(problems_only) is not bool
            or type(overlap_only) is not bool
            or not (0 <= offset <= self.limits.max_job_files and 1 <= limit <= 500)
        ):
            raise ImportError("invalid", "Choose a bounded import page.")
        view = 2 if overlap_only else 1 if problems_only else 0
        # Counts and page come from one snapshot, even while the checker advances.
        async with self.store.transaction() as conn:
            cursor = await conn.execute(
                _STATUS_COUNTS,
                [view, view, view, job_id],
            )
            row = await cursor.fetchone()
            assert row
            cursor = await conn.execute(
                _STATUS_ITEMS,
                [job_id, view, view, view, limit, offset],
            )
            rows = list(await cursor.fetchall())
        result = dict(row)
        result["skipped_files"] = (
            result["rejected_files"]
            + result["excluded_files"]
            + result["duplicate_files"]
            + result["held_files"]
            + result["unchecked_files"]
        )
        result["checked_files"] = (
            result["eligible_files"]
            + result["linked_files"]
            + result["low_quality_files"]
            + result["skipped_files"]
        )
        items = []
        for item in rows:
            entry = dict(item)
            entry["warnings"] = json.loads(item["warnings"])
            try:
                entry["match"] = json.loads(item["match"] or "{}")
            except ValueError:
                entry["match"] = {}
            entry["distinct"] = bool(entry.pop("distinct_song"))
            entry["keep_files"] = bool(entry["keep_files"])
            # Upgraded from the add-ons after a play (``upgrade.py``): from what to what.
            try:
                upgraded = json.loads(entry.pop("upgraded") or "{}")
            except ValueError:
                upgraded = {}
            entry["upgraded"] = (
                {"from": upgraded.get("quality", ""), "to": upgraded.get("upgraded_to", "")}
                if isinstance(upgraded, dict) and upgraded
                else None
            )
            items.append(entry)
        result["items"] = items
        result["next_offset"] = (
            offset + len(rows) if offset + len(rows) < result["filtered_total"] else None
        )
        return result

    async def listing(self, owner_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        await self._actor(owner_id, write=False)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ImportError("invalid", "Choose a bounded import history page.")
        rows = await self.store.fetchall(
            "SELECT id,state,revision,error,created FROM music_import_jobs"
            " WHERE owner_id=? AND library_id=? ORDER BY created DESC LIMIT ?",
            [owner_id, self.library_id, limit],
        )
        return [dict(row) for row in rows]

    async def cancel(self, owner_id: str, job_id: str) -> dict[str, Any]:
        # Do not wait for a scan/review holding the job lock. Every worker checks this
        # durable state after waits. Any already placed file is retained permanently.
        await self._job(owner_id, job_id, write=False)
        async with self.store.transaction() as conn:
            await conn.execute(
                "UPDATE music_import_jobs SET state='canceled',error='' WHERE id=? AND"
                " state<>'done'",
                [job_id],
            )
            await conn.execute(
                _RELEASE_UNPLACED,
                [job_id],
            )
        self.poke()
        return await self.status(owner_id, job_id)

    async def _release_unpublished(self, *, pending_only: bool = False) -> bool:
        """Clean one batch; a refused item keeps its bytes/quota and cannot block others.

        Startup clears empty receipts in bulk and finishes only recorded deletions.
        New filesystem work belongs to the worker. Cancellation still leaves a durable
        pending intent; ordinary failures are recorded per item without disabling imports.
        """
        try:
            return await self._cleanup_unpublished(pending_only=pending_only)
        except Exception as exc:
            # Even a failure recording a refusal must not kill startup/the worker.
            log.warning("unpublished import cleanup waits: %s", type(exc).__name__)
            return False

    async def _cleanup_unpublished(self, *, pending_only: bool) -> bool:
        binding = [self.library_id, self.storage.root_id, self.config_id]
        await self.store.execute(
            "UPDATE music_import_items SET received_cleanup='deleted',reserved_size=0"  # noqa: S608
            " WHERE received_size=0 AND received_cleanup='' AND id IN"
            " (SELECT i.id FROM music_import_items i JOIN music_import_jobs j ON j.id=i.job_id"
            " WHERE j.library_id=? AND j.root_id=? AND j.config_id=? AND " + _UNPUBLISHED + ")",
            binding,
        )
        pending = " AND i.received_cleanup='pending'" if pending_only else ""
        row = await self.store.fetchone(
            "SELECT j.id FROM music_import_jobs j JOIN music_import_items i ON i.job_id=j.id"  # noqa: S608
            " WHERE j.library_id=? AND j.root_id=? AND j.config_id=? AND "
            + _UNPUBLISHED
            + pending
            + " ORDER BY j.created,i.id LIMIT 1",
            binding,
        )
        if row is None:
            return False
        async with self._locks.hold(row["id"]):
            rows = await self.store.fetchall(
                "SELECT i.id,i.staging_name FROM music_import_items i"  # noqa: S608
                " JOIN music_import_jobs j ON j.id=i.job_id WHERE j.id=? AND "
                + _UNPUBLISHED
                + pending
                + " ORDER BY i.id LIMIT ?",
                [row["id"], RECEIVED_CLEANUP_BATCH],
            )
            if rows:
                placeholders = ",".join("?" for _ in rows)
                await self.store.execute(
                    "UPDATE music_import_items SET received_cleanup='pending' WHERE id IN ("  # noqa: S608
                    + placeholders
                    + ")",
                    [item["id"] for item in rows],
                )
            for item in rows:
                try:
                    await anyio.to_thread.run_sync(
                        self.storage.discard_unpublished, item["staging_name"]
                    )
                    # (The file a list's copy was made from too, and a copy taken back
                    # whose deletion is pending, before the reservation that counts them
                    # goes.)
                    await self._discard_listed(item["id"], item["staging_name"])
                    await self._discard_pending_copy(item["id"])
                except Exception as exc:
                    # Public ImportError messages are safe; OS errors can contain paths.
                    reason = str(exc) if isinstance(exc, ImportError) else type(exc).__name__
                    await self.store.execute(
                        "UPDATE music_import_items SET received_cleanup_error=? WHERE id=?",
                        [reason, item["id"]],
                    )
                    log.warning(
                        "unpublished import cleanup refused for item %s: %s", item["id"], reason
                    )
                    continue
                await self.store.execute(
                    "UPDATE music_import_items SET received_cleanup='deleted',reserved_size=0"
                    " WHERE id=? AND received_cleanup='pending'",
                    [item["id"]],
                )
        return bool(rows)

    async def _discard_listed(self, item_id: str, staging: str) -> None:
        """A file given its artist lists for a publication that never came (``lists.py``):
        the file the copy ``staging`` was made from goes too, and the list's record.
        Raises when it cannot be deleted: the caller keeps the item's reservation, which
        counts it. Deleting it again is harmless (a stop between the two is repeated)."""
        listed = await self.store.fetchone(
            "SELECT key,staging_before FROM artist_lists WHERE item_id=? AND kind='import'"
            " AND state='written' AND phase='' AND staging_after=?",
            [item_id, staging],
        )
        if listed is None:
            return
        await anyio.to_thread.run_sync(self.storage.discard_unpublished, listed["staging_before"])
        await self.store.execute("DELETE FROM artist_lists WHERE key=?", [listed["key"]])

    async def _discard_pending_copy(self, item_id: str) -> None:
        """A copy made for an artist list that is being given up (its ``artist_lists`` row
        in phase 'write', ``lists.py``: a take-back whose deletion a stop or a refusal left)
        goes, and the row's phase: before the item's reservation, which counts it, goes.
        Raises when it cannot be deleted. (Under the import's lock: never a copy being
        made.)"""
        row = await self.store.fetchone(
            "SELECT a.key,a.work,i.staging_name FROM artist_lists a JOIN music_import_items i"
            " ON i.id=a.item_id WHERE a.item_id=? AND a.kind='import' AND a.phase='write'",
            [item_id],
        )
        if row is None:
            return
        name = str(json.loads(row["work"] or "{}").get("staging") or "")
        if name and name != row["staging_name"]:
            await anyio.to_thread.run_sync(self.storage.discard_attempt, name)
        await self.store.execute(
            "UPDATE artist_lists SET state='failed',reason='interrupted',phase='',work=NULL"
            " WHERE key=? AND phase='write'",
            [row["key"]],
        )

    async def resume(self, owner_id: str, job_id: str) -> dict[str, Any]:
        async with self._locks.hold(job_id):
            job = await self._job(owner_id, job_id)
            if job["state"] == "paused":
                state = (
                    "approved"
                    if job["approved_revision"] is not None
                    else "checking"
                    if job["resume_state"] == "checking"
                    else "uploading"
                )
                async with self.store.transaction() as conn:
                    await conn.execute(
                        "UPDATE music_import_items SET error='' WHERE job_id=?"
                        " AND state IN ('placed','joined') AND error='indexing'",
                        [job_id],
                    )
                    await conn.execute(
                        "UPDATE music_import_jobs SET state=?,error=''"
                        " WHERE id=? AND state='paused'",
                        [state, job_id],
                    )
                self._wake.set()
        return await self.status(owner_id, job_id)

    def poke(self) -> None:
        """Have the worker look for work now (a removal changed which links are active)."""
        self._wake.set()

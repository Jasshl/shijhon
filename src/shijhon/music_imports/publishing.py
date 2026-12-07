"""Publishing approved imports: retained originals placed and credited, matched songs
linked, bounded batches, and the catalog's route and recheck of approved items.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

import anyio

from shijhon.collection.contracts import CollectionError, NativeAbsent
from shijhon.collection.origins import record_link_credit, record_verified_original
from shijhon.locks import fenced
from shijhon.matching.albums import Album, same_keys, same_name
from shijhon.matching.normalize import fold
from shijhon.music_imports import catalog_audio as audio
from shijhon.music_imports.intake import Intake, _facts
from shijhon.music_imports.model import AddingPaused, ImportError, NativeFile
from shijhon.music_imports.overlap import (
    CATALOG_SONG,
    LINKS,
    LOW_QUALITY,
    NEW,
    PUBLISHED,
    SAME_BYTES,
    CatalogRefused,
    Decision,
    Incoming,
    LibrarySong,
)
from shijhon.placeholders.daily_cap import reached

log = logging.getLogger(__name__)

LINK_BATCH = 200


SEPARATE = (
    "Navidrome shows this song as a separate album: its album details differ from the "
    "library's album."
)


REPLACED = (
    "The library's copy of this song was removed after the review, so this file was added instead."
)


MEANWHILE = "Another import added this song while this one waited; it is linked to that song."


CHANGED = (
    "The library changed after the review, so what happens to this file changed: review it again."
)


NOT_ADDED = "The catalog's version could not be added ({reason}), so this file was not added."


UNLINKED = "The catalog's version of this song is not in the library, so this file was not added."


PUBLISH_BATCH_FILES = 500


PUBLISH_BATCH_BYTES = 1024**3


def _plan(decision: Decision) -> tuple[Any, ...]:
    """What a decision does with a file at publication, for comparing a reviewed plan with
    the library as it is now: published as it is, published as a copy carrying an album's
    tags (with that album's identity), linked to a song, or not added."""
    if decision.outcome in PUBLISHED and decision.tags_from:
        return ("copy", tuple(decision.target_key))
    if decision.outcome in PUBLISHED:
        return ("publish",)
    if decision.outcome in LINKS:
        return ("link", decision.song.song_id if decision.song else "")
    return ("skip", decision.outcome)


def _approved_plan(item: Mapping[str, Any]) -> tuple[Any, ...]:
    """``_plan`` of a reviewed file's recorded decision (its ``outcome`` and ``match``)."""
    try:
        match = json.loads(item.get("match") or "{}")
    except ValueError:
        match = {}
    match = match if isinstance(match, dict) else {}
    outcome = str(item.get("outcome") or "")
    if outcome in PUBLISHED and match.get("tags_from"):
        return ("copy", tuple(match.get("target_key") or ()))
    if outcome in PUBLISHED:
        return ("publish",)
    if outcome in LINKS:
        return ("link", str(match.get("song_id") or ""))
    return ("skip", outcome)


class Publishing(Intake):
    async def _publishing(
        self, owner: str, job_id: str, *, revision: int | None = None
    ) -> dict[str, Any]:
        job = await self._job(owner, job_id)
        if job["state"] not in ("approved", "publishing") or (
            job["approved_revision"] is None
            or job["approved_revision"] != job["revision"]
            or (revision is not None and job["revision"] != revision)
        ):
            raise ImportError("stopped", "This import is no longer approved for publication.")
        return job

    async def _place(
        self,
        job: dict[str, Any],
        item: dict[str, Any],
        gate: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Durably place one approved original; scanning and credit are batch work.
        ``gate``: awaited after the staged file is verified, before anything is placed
        (raises ``AddingPaused``)."""
        owner, job_id = job["owner_id"], job["id"]
        await self._publishing(owner, job_id, revision=job["approved_revision"])
        if item["state"] == "eligible":
            await self._verify(item)
            if gate is not None:
                await gate()
            await self._publishing(owner, job_id, revision=job["approved_revision"])
            # Durable intent commits before the directory entry becomes visible.
            await self.store.execute(
                "UPDATE music_import_items SET state='placing',error='' WHERE id=? AND"
                " state='eligible'",
                [item["id"]],
            )
            item["state"] = "placing"
            await self._publishing(owner, job_id, revision=job["approved_revision"])
            try:
                self.storage.place(item["staging_name"], item["final_name"])
            except FileExistsError:
                # A first placement must never adopt even identical preexisting bytes.
                raise ImportError(
                    "collision",
                    "The reserved audio destination is occupied. Stop and check storage.",
                ) from None
        elif item["state"] == "placing":
            # Recovery may see either side of the atomic publication. A placed result
            # is accepted only when it is our staging inode, with exact recorded bytes.
            try:
                final = self.storage.file(item["final_name"], final=True)
            except FileNotFoundError:
                await self._verify(item)
                if gate is not None:
                    await gate()
                await self._publishing(owner, job_id, revision=job["approved_revision"])
                self.storage.place(item["staging_name"], item["final_name"])
            else:
                staged = self.storage.file(item["staging_name"])
                try:
                    a, b = os.fstat(final), os.fstat(staged)
                    if (a.st_dev, a.st_ino) != (b.st_dev, b.st_ino):
                        raise ImportError(
                            "collision", "The reserved audio destination is occupied."
                        )
                finally:
                    os.close(final)
                    os.close(staged)
        await self._verify(item, final=True)
        await self._publishing(owner, job_id, revision=job["approved_revision"])
        await self.store.execute(
            "UPDATE music_import_items SET state='placed' WHERE id=?", [item["id"]]
        )

    async def _native_evidence(self, job: dict[str, Any], item: dict[str, Any]) -> NativeFile:
        owner, job_id = job["owner_id"], job["id"]
        relative = self.storage.folder + "/" + item["final_name"]
        await self._publishing(owner, job_id, revision=job["approved_revision"])
        native = await self.native_lookup(owner, self.library_id, relative)
        await self._publishing(owner, job_id, revision=job["approved_revision"])
        if (
            native is None
            or native.path != relative
            or native.size != item["expected_size"]
            or not native.song_id
            or len(native.song_id) > 300
        ):
            raise ImportError("indexing", "Navidrome has not verified the exact imported file yet.")
        reused = await self.store.fetchone(
            "SELECT id FROM music_import_items WHERE song_id<>'' AND song_id=? AND id<>?",
            [native.song_id, item["id"]],
        )
        if reused:
            raise ImportError(
                "identity", "Navidrome reused an imported song identity. Stop and check indexing."
            )
        return native

    async def _credit(self, job: dict[str, Any], item: dict[str, Any], native: NativeFile) -> None:
        owner, job_id = job["owner_id"], job["id"]
        # Recheck *after* refresh; identity reuse/path changes cannot adopt another file.
        after = await self._native_evidence(job, item)
        if after != native:
            raise ImportError(
                "identity", "The imported native identity changed. Stop and check indexing."
            )
        await self._verify(item, final=True)
        await self._publishing(owner, job_id, revision=job["approved_revision"])
        track = await self.store.fetchone(
            "SELECT track_key FROM collection_tracks WHERE library_id=? AND song_id=?"
            " AND original=1 AND present=1",
            [self.library_id, native.song_id],
        )
        if not track:
            raise ImportError("indexing", "The imported song is not ready in the music index yet.")
        await self._publishing(owner, job_id, revision=job["approved_revision"])
        async with self.store.transaction() as conn:
            cursor = await conn.execute(
                "SELECT state,approved_revision,revision FROM music_import_jobs WHERE id=?",
                [job_id],
            )
            current = await cursor.fetchone()
            if (
                not current
                or current["state"] not in ("approved", "publishing")
                or (current["approved_revision"] != current["revision"])
                or current["revision"] != job["approved_revision"]
            ):
                raise ImportError("stopped", "This import was stopped.")
            cursor = await conn.execute(
                "SELECT id FROM music_import_items WHERE song_id<>'' AND song_id=? AND id<>?",
                [native.song_id, item["id"]],
            )
            if await cursor.fetchone():
                raise ImportError(
                    "identity",
                    "Navidrome reused an imported song identity. Stop and check indexing.",
                )
            await record_verified_original(
                conn,
                owner_id=owner,
                library_id=self.library_id,
                track_key=track["track_key"],
                song_id=native.song_id,
                provenance_id="import:" + item["id"],
                asset_id=item["asset_id"],
            )
            warnings = json.loads(item["warnings"] or "[]")
            expected = json.loads(item.get("match") or "{}").get("album_id")
            if expected:
                # The song was meant to join a library album; say so if Navidrome made a
                # second album of it after all (another tag than predicted).
                cursor = await conn.execute(
                    "SELECT album_id FROM collection_tracks WHERE library_id=? AND song_id=?",
                    [self.library_id, native.song_id],
                )
                placed = await cursor.fetchone()
                if placed and placed["album_id"] != expected and SEPARATE not in warnings:
                    warnings.append(SEPARATE)
            await conn.execute(
                "UPDATE music_import_items SET"
                " state='complete',song_id=?,track_key=?,error='',warnings=? WHERE id=?",
                [native.song_id, track["track_key"], json.dumps(warnings), item["id"]],
            )

    async def _linkable(
        self, owner: str, item: Mapping[str, Any], match: Mapping[str, Any]
    ) -> bool:
        """Whether the song a reviewed file is to be linked to is still that recording,
        right before the link: in the index, and by the importing caller's own native read
        of it, the same recording (and album) as the file. False when it is verifiably
        gone or became another recording - the file is then published instead (the checks
        before each publication batch decide how); an access failure stops the import."""
        song_id, track_key = str(match.get("song_id") or ""), str(match.get("track_key") or "")
        if not song_id or not track_key:
            return False
        row = await self.store.fetchone(
            "SELECT track_key FROM collection_tracks WHERE library_id=? AND song_id=?"
            " AND present=1",
            [self.library_id, song_id],
        )
        if not row or row["track_key"] != track_key:
            return False
        if str(match.get("reason") or "") == SAME_BYTES:
            return await self._same_bytes(owner, item, song_id, track_key)
        if self.native_song is None:
            return True
        try:
            native = await self.native_song(owner, self.library_id, song_id)
        except NativeAbsent:
            return False
        except CollectionError:
            raise ImportError(
                "access", "The library song this import links to could not be verified."
            ) from None
        if native.get("id") != song_id:
            return False
        if item.get("outcome") == LOW_QUALITY:
            return True  # the catalog's reviewed version of the file, not the file itself
        current = LibrarySong.of_index(
            {"song_id": song_id, "track_key": track_key, "album_id": native.get("albumId") or ""},
            native,
            placeholder=False,
        )
        incoming = Incoming(str(item["id"]), _facts(item))
        if not same_keys(incoming.keys, current.keys):
            return False
        if not fold(incoming.album):
            return True
        return same_name(
            Album(incoming.album, incoming.album_artist), Album(current.album, current.album_artist)
        )

    async def _same_bytes(
        self, owner: str, item: Mapping[str, Any], song_id: str, track_key: str
    ) -> bool:
        """Whether a file reviewed as exactly the bytes an earlier import published
        (``overlap.SAME_BYTES``) may be linked to that song now: that import's receipt
        still names this song and these bytes, its published file still holds them
        (``Storage.holds``: the retained file, or one of the same size and digest put in its
        place; what cannot be told stops the import), and the importing caller's
        native read shows the song at that path with that size. Its tags are not compared
        with the song's: these are the same bytes, which Navidrome may describe otherwise
        than the file's tags (an untagged file's name is its title, a Shorten file has no
        length to read). False when that no longer holds - the file is then published
        instead, ``_recheck`` deciding again with the same receipt checks; Navidrome
        showing the song at another file stops the import."""
        row = await self.store.fetchone(
            "SELECT i.final_name,i.staging_name,i.expected_size FROM music_import_items i"
            " JOIN music_import_jobs j ON j.id=i.job_id"
            " JOIN collection_tracks t ON t.library_id=j.library_id AND t.song_id=i.song_id"
            " AND t.present=1 WHERE j.library_id=? AND j.root_id=? AND i.state='complete'"
            " AND i.song_id=? AND i.digest=? AND i.job_id<>? AND t.track_key=? LIMIT 1",
            [
                self.library_id,
                self.storage.root_id,
                song_id,
                item["digest"],
                item["job_id"],
                track_key,
            ],
        )
        if row is None or not await anyio.to_thread.run_sync(
            self.storage.holds,
            row["final_name"],
            row["staging_name"],
            row["expected_size"],
            item["digest"],
        ):
            return False
        if self.native_song is None:
            return True
        try:
            native = await self.native_song(owner, self.library_id, song_id)
        except NativeAbsent:
            # Gone from Navidrome, still in the index: the index learns it first, so that
            # the check before this file's publication does not link it again.
            try:
                await self.refresh(owner, self.library_id)
            except CollectionError:
                raise ImportError(
                    "access", "The library could not be read with your access. Sign in again."
                ) from None
            return False
        except CollectionError:
            raise ImportError(
                "access", "The library song this import links to could not be verified."
            ) from None
        if (
            native.get("id") != song_id
            or native.get("path") != self.storage.folder + "/" + row["final_name"]
            or native.get("size") != row["expected_size"]
        ):
            raise ImportError(
                "identity",
                "Navidrome shows the imported song this file links to at another file."
                " Stop and check indexing.",
            )
        return True

    async def _link_matched(self, job: dict[str, Any]) -> bool:
        """Link a bounded batch of approved files to the songs the library already has.
        A song that went away or changed since the review gets this file published
        instead."""
        owner, job_id, revision = job["owner_id"], job["id"], job["approved_revision"]
        rows = await self.store.fetchall(
            "SELECT * FROM music_import_items WHERE job_id=? AND state='matched'"
            " ORDER BY id LIMIT ?",
            [job_id, LINK_BATCH],
        )
        for row in rows:
            item = dict(row)
            match = json.loads(item["match"] or "{}")
            song_id, track_key = str(match.get("song_id") or ""), str(match.get("track_key") or "")
            await self._publishing(owner, job_id, revision=revision)
            if not await self._linkable(owner, item, match):
                await self._publishing(owner, job_id, revision=revision)
                if item["outcome"] == LOW_QUALITY:
                    warnings = [*json.loads(item["warnings"] or "[]"), UNLINKED]
                    await self.store.execute(
                        "UPDATE music_import_items SET state='skipped',warnings=?"
                        " WHERE id=? AND state='matched'",
                        [json.dumps(warnings), item["id"]],
                    )
                    continue
                # Published as a new song; the check before its publication batch
                # (``_recheck``) compares it with the library as it is then.
                warnings = [*json.loads(item["warnings"] or "[]"), REPLACED]
                evidence = Decision(NEW, reason=REPLACED).evidence(
                    Incoming(item["id"], _facts(item))
                )
                await self.store.execute(
                    "UPDATE music_import_items SET state='eligible',outcome=?,match=?,warnings=?"
                    " WHERE id=? AND state='matched'",
                    [NEW, json.dumps(evidence), json.dumps(warnings), item["id"]],
                )
                continue
            async with self.store.transaction() as conn:
                cursor = await conn.execute(
                    "SELECT state,approved_revision,revision FROM music_import_jobs WHERE id=?",
                    [job_id],
                )
                current = await cursor.fetchone()
                if (
                    not current
                    or current["state"] not in ("approved", "publishing")
                    or current["approved_revision"] != current["revision"]
                    or current["revision"] != revision
                ):
                    raise ImportError("stopped", "This import was stopped.")
                catalog_song = item["outcome"] == CATALOG_SONG
                # Its audio goes into the catalog song unless the review said it may not
                # (``match.audio`` False: below the importer's minimum, the gate's).
                fills = catalog_song and match.get("audio", True) is not False
                await conn.execute(
                    "INSERT INTO music_import_links(item_id,job_id,owner_id,library_id,"
                    "track_key,song_id,kind,credited,active,created,audio)"
                    " VALUES (?,?,?,?,?,?,?,0,1,?,?)",
                    [
                        item["id"],
                        job_id,
                        owner,
                        self.library_id,
                        track_key,
                        song_id,
                        "catalog_song"
                        if catalog_song or item["outcome"] == LOW_QUALITY
                        else "library",
                        time.time(),
                        # Next, by ``_catalog_audio``.
                        audio.PENDING if fills and self.catalog_audio else "",
                    ],
                )
                credited = await record_link_credit(
                    conn,
                    owner_id=owner,
                    library_id=self.library_id,
                    track_key=track_key,
                    song_id=song_id,
                    item_id=item["id"],
                )
                await conn.execute(
                    "UPDATE music_import_links SET credited=? WHERE item_id=?",
                    [int(credited), item["id"]],
                )
                await conn.execute(
                    "UPDATE music_import_items SET state='linked',error='' WHERE id=?"
                    " AND state='matched'",
                    [item["id"]],
                )
        return bool(rows)

    async def _route_catalog(self, job: dict[str, Any]) -> bool:
        """Add one reviewed catalog release of a low-quality album to the library and point
        its files at their catalog songs, to be linked (``_link_matched``). A refusal that
        a retry does not change leaves those files not added, saying why; anything else
        pauses the import for a retry."""
        owner, job_id, revision = job["owner_id"], job["id"], job["approved_revision"]
        rows = await self.store.fetchall(
            "SELECT * FROM music_import_items WHERE job_id=? AND state='catalog'"
            " ORDER BY id LIMIT 500",
            [job_id],
        )
        if not rows:
            return False
        items = [dict(r) for r in rows]
        matches = {item["id"]: json.loads(item["match"] or "{}") for item in items}
        release = str(matches[items[0]["id"]].get("release") or "")
        fingerprint = str(matches[items[0]["id"]].get("fingerprint") or "")
        group = [i for i in items if matches[i["id"]].get("release") == release]
        tracks = sorted({str(matches[i["id"]].get("track") or "") for i in group} - {""})
        await self._publishing(owner, job_id, revision=revision)

        async def authorize() -> None:
            await self._publishing(owner, job_id, revision=revision)

        if self.catalog is None or not release or not tracks:
            songs: dict[str, str] = {}
            refused = "no catalog is set up"
        else:
            try:
                songs = await self.catalog.add(
                    release, tracks, fingerprint=fingerprint, authorize=authorize, owner=owner
                )
                refused = ""
            except CatalogRefused as exc:
                songs, refused = {}, str(exc) or "the library refused it"
            except ImportError:
                raise
            except Exception as exc:
                if reached(exc):
                    # The account's daily cap on adding: the import waits (its own
                    # words on the page), and goes on from here when it is resumed.
                    raise ImportError(
                        "daily_limit",
                        "The daily limit of added releases is reached, so the catalog's "
                        "version was not added. Resume later to add it.",
                    ) from None
                raise ImportError(
                    "catalog", "The catalog's version could not be added yet. Resume to retry."
                ) from exc
        if songs:
            await self._publishing(owner, job_id, revision=revision)
            await self.refresh(owner, self.library_id)
        await self._publishing(owner, job_id, revision=revision)
        async with self.store.transaction() as conn:
            for item in group:
                match = matches[item["id"]]
                song_id = songs.get(str(match.get("track") or ""), "")
                found = None
                if song_id:
                    cursor = await conn.execute(
                        "SELECT track_key,album_id,title,album FROM collection_tracks"
                        " WHERE library_id=? AND song_id=? AND present=1",
                        [self.library_id, song_id],
                    )
                    found = await cursor.fetchone()
                if found is None:
                    reason = refused or "its catalog song did not appear in the library"
                    warnings = [
                        *json.loads(item["warnings"] or "[]"),
                        NOT_ADDED.format(reason=reason),
                    ]
                    await conn.execute(
                        "UPDATE music_import_items SET state='skipped',warnings=?"
                        " WHERE id=? AND state='catalog'",
                        [json.dumps(warnings), item["id"]],
                    )
                    continue
                match.update(
                    song_id=song_id,
                    track_key=found["track_key"],
                    album_id=found["album_id"],
                    title=found["title"],
                    album=found["album"],
                )
                await conn.execute(
                    "UPDATE music_import_items SET state='matched',match=?"
                    " WHERE id=? AND state='catalog'",
                    [json.dumps(match), item["id"]],
                )
        return True

    async def _recheck(self, job: dict[str, Any], batch: list[dict[str, Any]]) -> bool:
        """Before a publication batch, every file of it still to be published - also a
        copy carrying an album's tags - is compared again with the library as it is now
        (``_decide``). A file another import or anything else meanwhile added to the
        library is linked to that song instead; any other change of the reviewed plan (a
        song that would now make a second album of its name, a copy whose album changed)
        takes the import back to review. True when something changed."""
        pending = [i for i in batch if i["state"] == "eligible"]
        if not pending:
            return False
        owner, job_id, revision = job["owner_id"], job["id"], job["approved_revision"]
        wanted = sorted({i["derived_from"] or i["id"] for i in pending})
        originals = {
            r["id"]: dict(r)
            for r in await self.store.fetchall(
                "SELECT * FROM music_import_items WHERE job_id=? AND id IN"
                " (SELECT value FROM json_each(?))",
                [job_id, json.dumps(wanted)],
            )
        }
        decisions = await self._decide(
            owner, job_id, await self._context(job_id, list(originals.values())), gate=False
        )
        links: list[tuple[dict[str, Any], Decision]] = []
        changed: list[str] = []
        for item in pending:
            original = originals.get(item["derived_from"] or item["id"])
            decision = decisions.get(original["id"]) if original else None
            if original is None or decision is None:
                changed.append(item["derived_from"] or item["id"])
                continue
            if _plan(decision) == _approved_plan(original):
                continue
            if (
                not item["derived_from"]
                and _approved_plan(original) == ("publish",)
                and decision.outcome in LINKS
            ):
                links.append((original, decision))
            else:
                changed.append(original["id"])
        if changed:
            await self._back_to_review(job, changed)
            return True
        if not links:
            return False
        await self._publishing(owner, job_id, revision=revision)
        async with self.store.transaction() as conn:
            for row, decision in links:
                evidence = decision.evidence(Incoming(row["id"], _facts(row)))
                warnings = [*json.loads(row["warnings"] or "[]"), MEANWHILE]
                await conn.execute(
                    "UPDATE music_import_items SET state='matched',outcome=?,match=?,warnings=?"
                    " WHERE id=? AND state='eligible'",
                    [decision.outcome, json.dumps(evidence), json.dumps(warnings), row["id"]],
                )
        return True

    async def _back_to_review(self, job: dict[str, Any], changed: Sequence[str]) -> None:
        """The library changed so that the approved plan of these files no longer holds:
        the import goes back to review (checking first), and needs a new approval.
        Placed, published and linked files stay as they are."""
        owner, job_id, revision = job["owner_id"], job["id"], job["approved_revision"]
        await self._publishing(owner, job_id, revision=revision)
        async with self.store.transaction() as conn:
            cursor = await conn.execute(
                "SELECT state,approved_revision,revision FROM music_import_jobs WHERE id=?",
                [job_id],
            )
            current = await cursor.fetchone()
            if (
                not current
                or current["state"] not in ("approved", "publishing")
                or current["revision"] != revision
            ):
                raise ImportError("stopped", "This import is no longer approved for publication.")
            for ident in sorted(set(changed)):
                cursor = await conn.execute(
                    "SELECT warnings FROM music_import_items WHERE id=?", [ident]
                )
                row = await cursor.fetchone()
                warnings = json.loads(row["warnings"] or "[]") if row else []
                if row and CHANGED not in warnings:
                    await conn.execute(
                        "UPDATE music_import_items SET warnings=? WHERE id=?",
                        [json.dumps([*warnings, CHANGED]), ident],
                    )
            await self._reset_overlap(conn, job_id)
            await conn.execute(
                "UPDATE music_import_jobs SET state='checking',approved_revision=NULL,"
                "approval_key=NULL,approved_at=NULL,error='' WHERE id=?",
                [job_id],
            )
        await self._discard_reset(job_id)

    async def _legacy(self, job: dict[str, Any]) -> bool:
        """Approved files without facts (and without a decision against the library) are
        read again (one per step), then compared with the library like the
        review does. Unless every such file would still be published as it is, the
        import goes back to review. Placed files keep their placement. True when it did
        something."""
        owner, job_id, revision = job["owner_id"], job["id"], job["approved_revision"]
        row = await self.store.fetchone(
            "SELECT * FROM music_import_items WHERE job_id=? AND state='eligible'"
            " AND derived_from='' AND facts='' ORDER BY id LIMIT 1",
            [job_id],
        )
        if row:
            item = dict(row)
            error, facts = "", dict[str, Any]()
            try:
                await self._verify(item)
                _, facts = await self._probe(item)
            except (ImportError, OSError) as exc:
                error = exc.code if isinstance(exc, ImportError) else "changed"
            await self._publishing(owner, job_id, revision=revision)
            if error:
                await self.store.execute(
                    "UPDATE music_import_items SET state='rejected',error=?,facts='{}'"
                    " WHERE id=? AND state='eligible' AND facts=''",
                    [error, item["id"]],
                )
                await self._back_to_review(job, [item["id"]])
            else:
                await self.store.execute(
                    "UPDATE music_import_items SET facts=? WHERE id=? AND state='eligible'"
                    " AND facts=''",
                    [json.dumps(facts), item["id"]],
                )
            return True
        rows = [
            dict(r)
            for r in await self.store.fetchall(
                "SELECT * FROM music_import_items WHERE job_id=? AND state='eligible'"
                " AND derived_from='' AND outcome='' ORDER BY id LIMIT ?",
                [job_id, PUBLISH_BATCH_FILES],
            )
        ]
        if not rows:
            return False
        decisions = await self._decide(owner, job_id, await self._context(job_id, rows))
        changed = [
            r["id"]
            for r in rows
            if r["id"] not in decisions
            or _plan(decisions[r["id"]]) != ("publish",)
            or decisions[r["id"]].outcome == LOW_QUALITY
        ]
        if changed:
            await self._back_to_review(job, changed)
            return True
        await self._publishing(owner, job_id, revision=revision)
        async with self.store.transaction() as conn:
            for item in rows:
                decision = decisions[item["id"]]
                evidence = decision.evidence(Incoming(item["id"], _facts(item)))
                await conn.execute(
                    "UPDATE music_import_items SET outcome=?,match=? WHERE id=?"
                    " AND state='eligible' AND outcome=''",
                    [decision.outcome, json.dumps(evidence), item["id"]],
                )
        return True

    async def _batch(self, job_id: str) -> list[dict[str, Any]]:
        # Recover already placed/uncertain originals before adding new approved ones.
        rows = await self.store.fetchall(
            "SELECT * FROM music_import_items WHERE job_id=?"
            " AND state IN ('eligible','placing','placed') AND error<>'indexing'"
            " ORDER BY CASE WHEN state='eligible' THEN 1 ELSE 0 END,id LIMIT ?",
            [job_id, PUBLISH_BATCH_FILES],
        )
        batch: list[dict[str, Any]] = []
        total = 0
        for row in rows:
            size = row["expected_size"]
            if batch and total + size > PUBLISH_BATCH_BYTES:
                break
            batch.append(dict(row))
            total += size
        return batch

    async def _publish_batch(self, job: dict[str, Any], batch: list[dict[str, Any]]) -> None:
        # Placing, scanning and recording span Shijhon's and Navidrome's databases: never
        # while a backup notes the stores (``locks.Pause``).
        async with fenced(self.fence):
            await self._publish_fenced(job, batch)

    async def _publish_fenced(self, job: dict[str, Any], batch: list[dict[str, Any]]) -> None:
        if self.lists is not None:
            # (Files that name several artists in one text: each artist, when the catalogs
            # list them - before they are placed, so Navidrome never shows the joined one.)
            async def still() -> None:  # (stopped meanwhile: raises)
                await self._publishing(
                    job["owner_id"], job["id"], revision=job["approved_revision"]
                )

            await still()
            await self.lists.at_publish_batch(job, batch, still)
        # The album grouping is asked once, under the job's lock and the fence, right
        # before the batch's first placement (after its file is verified): once placing
        # began - here, or in an earlier tick a stop cut short - the whole batch is placed,
        # scanned and recorded, so that a pause never leaves it half done; the next batch
        # sees the pause.
        begun = any(item["state"] in ("placing", "placed") for item in batch)

        async def gate() -> None:
            nonlocal begun
            if not begun and await self.adding_paused():
                raise AddingPaused
            begun = True

        for item in batch:
            await self._place(job, item, gate)
        owner, job_id, revision = job["owner_id"], job["id"], job["approved_revision"]
        await self._publishing(owner, job_id, revision=revision)
        await self.scan([self.storage.folder])
        await self._publishing(owner, job_id, revision=revision)
        evidence: list[tuple[dict[str, Any], NativeFile]] = []
        identities: set[str] = set()
        for item in batch:
            try:
                native = await self._native_evidence(job, item)
            except ImportError as exc:
                if exc.code != "indexing":
                    raise
                await self._hold_unindexed(item)
                continue
            if native.song_id in identities:
                raise ImportError("identity", "Navidrome reused an imported song identity.")
            identities.add(native.song_id)
            evidence.append((item, native))
        await self._publishing(owner, job_id, revision=revision)
        await self.refresh(owner, self.library_id)
        await self._publishing(owner, job_id, revision=revision)
        for item, native in evidence:
            try:
                await self._credit(job, item, native)
            except ImportError as exc:
                if exc.code != "indexing":
                    raise
                await self._hold_unindexed(item)

    async def _hold_unindexed(self, item: dict[str, Any]) -> None:
        await self.store.execute(
            "UPDATE music_import_items SET error='indexing'"
            " WHERE (id=? AND state='placed') OR (id=? AND state='joined')",
            [item["id"], item.get("derived_from", "")],
        )

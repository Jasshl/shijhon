"""Imports' audio in place of the catalog songs they matched, and taken out again
(``catalog_audio.py``).
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Sequence
from pathlib import PurePosixPath
from typing import Any

import anyio

from shijhon.music_imports import catalog_audio as audio
from shijhon.music_imports.intake import COPY_SLACK, Intake
from shijhon.music_imports.model import ImportError
from shijhon.music_imports.overlap import LINKED, LOW_QUALITY, quality_of

log = logging.getLogger(__name__)

AUDIO_TRIES = 10  # an import's audio for a catalog song: attempts that had to wait


AUDIO_RETRY = 30.0  # seconds before such an attempt is made again (times the attempts)


# A catalog-song link's audio values other than ``placed`` (``catalog_audio.py``; "": none
# to put in).
_NOT_PLACED = ("", audio.PENDING, audio.KEPT, audio.UNTAGGABLE, audio.LOW_QUALITY, audio.FAILED)


class CatalogAudioLinks(Intake):
    async def _catalog_audio(self) -> bool:
        """One step of putting imports' audio in place of the catalog songs they matched
        (``catalog_audio.py``), or taking it out again: an active link whose audio is to
        be in place (also again, when its file went or the song's own audio went), or an
        inactive one (its import removed) whose audio is in place. The copy is reserved
        against the importer's storage before it is made and released only once the song
        is known not to play it (also a link whose record a stop left behind the song: its
        audio in place is recorded as such). A step that has to wait (``pending``) or fails
        is tried again later, a bounded number of times for putting audio in; one link's
        failure never stops the others. False: nothing to do now."""
        if self.catalog_audio is None:
            return False
        rows = await self.store.fetchall(
            "SELECT l.item_id,l.job_id,l.song_id,l.owner_id,l.active,l.audio,l.reserved,"
            "i.staging_name,"
            "i.final_name,i.facts,i.state,i.received_size,p.state AS placeholder_state"
            " FROM music_import_links l"
            " JOIN music_import_items i ON i.id=l.item_id"
            " LEFT JOIN placeholders p ON p.song_id=l.song_id"
            " WHERE l.kind='catalog_song' AND l.library_id=? AND ("
            " (l.active=1 AND l.audio='pending')"
            " OR (l.active=1 AND l.audio='placed'"
            "  AND NOT (p.state='delivered' AND p.import_item=l.item_id))"
            " OR (l.active=1 AND l.audio='kept' AND p.state='placeholder')"
            " OR (l.active=0 AND l.audio='placed')"
            " OR (l.audio NOT IN ('pending','placed') AND l.reserved>0)"
            " OR (l.audio NOT IN ('pending','placed')"
            "  AND p.state='delivered' AND p.import_item=l.item_id))"
            " ORDER BY l.created,l.item_id LIMIT 50",
            [self.library_id],
        )
        now = time.monotonic()
        link = next(
            (dict(r) for r in rows if self._later.get(r["item_id"], (0, 0))[0] <= now), None
        )
        if link is None:
            return False
        try:
            outcome = await self._catalog_step(link)
        except Exception as exc:  # this link waits; the others go on
            log.warning("an import's audio for a catalog song failed: %s", type(exc).__name__)
            outcome = audio.PENDING
        if outcome == audio.PENDING:
            tries = self._later.get(link["item_id"], (0.0, 0))[1] + 1
            if link["active"] and tries >= AUDIO_TRIES and await self._absent(link):
                await self._audio_is(link, audio.FAILED, ("pending", "placed", "kept"))
                await self._release_audio(link)
                self._later.pop(link["item_id"], None)
            else:
                self._later[link["item_id"]] = (now + min(AUDIO_RETRY * tries, 3600.0), tries)
            return True
        self._later.pop(link["item_id"], None)
        return True

    async def _catalog_step(self, link: dict[str, Any]) -> str:
        """One link's step (``_catalog_audio``): its outcome. It starts from what the song
        plays (``CatalogSongAudio.holds``, a swap a stop interrupted put right first): this
        import's audio in place is the link's, recorded as placed and reserved - also after
        a stop between the engine's commit and the link's record, whatever changed since
        (the importer's minimum, say) - and taken out when its import was removed. A
        reservation goes only once the song is known not to play it."""
        assert self.catalog_audio is not None
        song, item = link["song_id"], link["item_id"]
        if await self.catalog_audio.holds(song, item):
            if link["audio"] != audio.PLACED:
                await self._hold_audio(link)
                await self._audio_is(link, audio.PLACED, _NOT_PLACED)
                link["audio"] = audio.PLACED
            if link["active"]:
                return audio.PLACED
            await self.catalog_audio.take(song, item)
            self._forget(song)
            if await self.catalog_audio.holds(song, item):
                return audio.PENDING  # not taken out yet: tried again
        if not link["active"]:
            async with self.store.transaction() as conn:
                await conn.execute(
                    "UPDATE music_import_links SET audio='pending' WHERE item_id=?"
                    " AND audio='placed' AND active=0",
                    [item],
                )
                await self._release_audio(link, conn)
            return audio.PLACED
        if link["audio"] not in ("pending", "placed"):
            # Not in place (a copy not made, or gone): its reservation goes. A song that had
            # audio of its own (``kept``) is tried again once it is a placeholder again.
            if link["reserved"]:
                await self._release_audio(link)
            if not (link["audio"] == audio.KEPT and link["placeholder_state"] == "placeholder"):
                return audio.FAILED
        facts = json.loads(link["facts"] or "{}")
        facts = facts if isinstance(facts, dict) else {}
        suffix = PurePosixPath(link["final_name"] or "").suffix.lower()
        if not facts.get("taggable") or suffix not in audio.SUFFIXES:
            outcome = audio.UNTAGGABLE
        elif self.minimum is not None and not (await self.minimum(link["owner_id"])).met_by(
            quality_of(facts.get("quality"))
        ):
            outcome = audio.LOW_QUALITY
        elif not await self._reserve_audio(link):
            outcome = audio.FAILED  # beyond the importer's storage: it stays a plain link
        else:
            try:
                source = await anyio.to_thread.run_sync(self.storage.file, link["staging_name"])
            except (OSError, ImportError):
                outcome = audio.FAILED  # its received file is not retained (stopped early)
            else:
                try:
                    outcome = await self.catalog_audio.put(
                        link["song_id"],
                        link["item_id"],
                        source,
                        suffix,
                        authorize=lambda: self.audio_authorize(link["owner_id"], link["job_id"]),
                    )
                finally:
                    os.close(source)
                self._forget(link["song_id"])
                if outcome == audio.FAILED and await self.catalog_audio.holds(song, item):
                    outcome = audio.PLACED  # (a swap whose record was not known: in place)
        await self._audio_is(link, outcome, ("pending", "placed", "kept"))
        if outcome not in (audio.PLACED, audio.PENDING):
            await self._release_audio(link)
        return outcome

    async def _absent(self, link: dict[str, Any]) -> bool:
        """Whether the catalog song is known not to play this link's import's audio."""
        assert self.catalog_audio is not None
        try:
            return not await self.catalog_audio.holds(link["song_id"], link["item_id"])
        except Exception:  # not known now
            return False

    async def _hold_audio(self, link: dict[str, Any]) -> None:
        """This import's audio is in place: its copy stays reserved against the importer's
        storage - reserved now when it is not (a stop left it without), within the limits
        or not: its bytes are there."""
        if link["reserved"]:
            return
        size = int(link["received_size"] or 0) + COPY_SLACK
        async with self._locks.hold("admission"), self.store.transaction() as conn:
            cursor = await conn.execute(
                "UPDATE music_import_links SET reserved=? WHERE item_id=? AND reserved=0",
                [size, link["item_id"]],
            )
            if cursor.rowcount:
                await conn.execute(
                    "UPDATE music_import_items SET reserved_size=reserved_size+? WHERE id=?",
                    [size, link["item_id"]],
                )
        link["reserved"] = size

    def _forget(self, song_id: str) -> None:
        if self.forget is not None:
            self.forget(song_id)

    async def _reserve_audio(self, link: dict[str, Any]) -> bool:
        """The copy's bytes reserved against the importer's storage (once)."""
        if link["reserved"]:
            return True
        size = int(link["received_size"] or 0) + COPY_SLACK
        async with self._locks.hold("admission"):
            try:
                await self._capacity(link["owner_id"], size)
            except ImportError:
                return False
            async with self.store.transaction() as conn:
                cursor = await conn.execute(
                    "UPDATE music_import_links SET reserved=? WHERE item_id=? AND reserved=0",
                    [size, link["item_id"]],
                )
                if cursor.rowcount:
                    await conn.execute(
                        "UPDATE music_import_items SET reserved_size=reserved_size+? WHERE id=?",
                        [size, link["item_id"]],
                    )
        link["reserved"] = size
        return True

    async def _release_audio(self, link: dict[str, Any], conn: Any = None) -> None:
        """The copy's reservation goes (it was not made, or is gone again)."""
        if conn is None:
            async with self.store.transaction() as conn:
                await self._release_audio(link, conn)
            return
        cursor = await conn.execute(
            "SELECT reserved FROM music_import_links WHERE item_id=?", [link["item_id"]]
        )
        row = await cursor.fetchone()
        if row and row["reserved"]:
            await conn.execute(
                "UPDATE music_import_items SET reserved_size=max(0,reserved_size-?) WHERE id=?",
                [row["reserved"], link["item_id"]],
            )
            await conn.execute(
                "UPDATE music_import_links SET reserved=0 WHERE item_id=?", [link["item_id"]]
            )
        link["reserved"] = 0

    async def _audio_is(self, link: dict[str, Any], value: str, was: Sequence[str]) -> None:
        marks = ",".join("?" for _ in was)
        await self.store.execute(
            f"UPDATE music_import_links SET audio=? WHERE item_id=? AND audio IN ({marks})",  # noqa: S608
            [value, link["item_id"], *was],
        )

    async def _release_linked(self, job: dict[str, Any] | None = None) -> bool:
        """A linked file's received bytes are not kept, nor a low-quality file's whose
        album came from the catalog (a catalog song's are: a later stage puts its audio
        into that song). Its reservation goes only after its bytes are deleted (and the
        deletion is synced), also for an import stopped or finished meanwhile (``job``
        None: those). Repeated after an interruption. True when there was any."""
        if job is not None:
            rows = await self.store.fetchall(
                "SELECT id,staging_name FROM music_import_items WHERE job_id=? AND state='linked'"
                " AND outcome IN (?,?) AND reserved_size>0 ORDER BY id LIMIT 500",
                [job["id"], LINKED, LOW_QUALITY],
            )
        else:
            rows = await self.store.fetchall(
                "SELECT i.id,i.staging_name FROM music_import_items i"
                " JOIN music_import_jobs j ON j.id=i.job_id WHERE j.library_id=? AND j.root_id=?"
                " AND j.state IN ('canceled','done') AND i.state='linked'"
                " AND i.outcome IN (?,?) AND i.reserved_size>0 ORDER BY i.id LIMIT 500",
                [self.library_id, self.storage.root_id, LINKED, LOW_QUALITY],
            )
        for row in rows:
            await anyio.to_thread.run_sync(self.storage.discard_attempt, row["staging_name"])
            await self._discard_listed(row["id"], row["staging_name"])  # (its list's original)
            await self._discard_pending_copy(row["id"])
            await self.store.execute(
                "UPDATE music_import_items SET reserved_size=0 WHERE id=? AND state='linked'",
                [row["id"]],
            )
        return bool(rows)

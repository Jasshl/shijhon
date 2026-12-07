"""Owner-bound intake, frozen review and explicit retained-original publication: the
service, whose worker steps through ``Intake``, ``Publishing`` and
``CatalogAudioLinks``.
"""

from __future__ import annotations

import anyio

from shijhon.locks import fenced
from shijhon.music_imports.audio_links import CatalogAudioLinks
from shijhon.music_imports.model import AddingPaused, ImportError
from shijhon.music_imports.publishing import Publishing

IDLE_SECONDS = 60.0  # the worker looks for work it postponed at least this often


class MusicImports(Publishing, CatalogAudioLinks):
    async def tick(self) -> bool:
        """Check one private file or publish/reconcile one bounded approved batch."""
        async with self._worker:
            if await self._release_unpublished():
                return True
            row = await self.store.fetchone(
                "SELECT * FROM music_import_jobs WHERE state IN"
                " ('checking','approved','publishing')"
                " ORDER BY created LIMIT 1"
            )
            if row and row["state"] != "checking" and await self.adding_paused():
                # Nothing is published while the library's album grouping pauses
                # additions (the dashboard says why); files are still checked.
                row = await self.store.fetchone(
                    "SELECT * FROM music_import_jobs WHERE state='checking'"
                    " ORDER BY created LIMIT 1"
                )
            if not row:
                # Upgrades a stop interrupted are rolled back first, then copies a new
                # review gave up and stopped imports' linked files are deleted, then
                # imports' audio goes into (or out of) their catalog songs.
                async with fenced(self.fence):  # (files, scans and both databases)
                    if await self.upgrades.recover():
                        return True
                    if await self._discard_copies():
                        return True
                    if await self._release_linked():
                        return True
                    return await self._catalog_audio()
            job = dict(row)
            async with self._locks.hold(job["id"]):
                try:
                    if job["state"] == "checking":
                        await self._check_one(job)
                        return True
                    # (Linking, routing and publishing span both databases.)
                    async with fenced(self.fence):
                        await self._publishing(job["owner_id"], job["id"])
                        await self.store.execute(
                            "UPDATE music_import_jobs SET state='publishing' WHERE id=?"
                            " AND state IN ('approved','publishing')",
                            [job["id"]],
                        )
                        if await self._legacy(job):
                            return True
                        if await self._link_matched(job):
                            return True
                        if await self._route_catalog(job):
                            return True
                        await self._release_linked(job)
                        batch = await self._batch(job["id"])
                        if batch and await self._recheck(job, batch):
                            return True
                        if batch:
                            await self._publish_batch(job, batch)
                        pending = await self.store.fetchone(
                            "SELECT 1 FROM music_import_items WHERE job_id=?"
                            " AND state IN ('eligible','placing','placed','matched','catalog')"
                            " AND error<>'indexing' LIMIT 1",
                            [job["id"]],
                        )
                        if not pending:
                            if await self.store.fetchone(
                                "SELECT 1 FROM music_import_items WHERE job_id=?"
                                " AND state='placed' AND error='indexing' LIMIT 1",
                                [job["id"]],
                            ):
                                raise ImportError(
                                    "indexing", "Some retained files are not indexed yet."
                                )
                            await self._publishing(job["owner_id"], job["id"])
                            await self.store.execute(
                                "UPDATE music_import_jobs SET state='done',error='' WHERE id=?"
                                " AND state='publishing'",
                                [job["id"]],
                            )
                except AddingPaused:  # (it waits, approved: nothing placed meanwhile)
                    return False
                except Exception as exc:
                    code = exc.code if isinstance(exc, ImportError) else "retry"
                    await self.store.execute(
                        "UPDATE music_import_jobs SET"
                        " resume_state=state,state='paused',error=? WHERE id=?"
                        " AND state IN ('checking','approved','publishing')",
                        [code, job["id"]],
                    )
                except BaseException:
                    with anyio.CancelScope(shield=True):
                        await self.store.execute(
                            "UPDATE music_import_jobs SET"
                            " resume_state=state,state='paused',error='interrupted' WHERE id=?"
                            " AND state IN ('checking','approved','publishing')",
                            [job["id"]],
                        )
                    raise
            return True

    async def run(self) -> None:
        while True:
            self._wake = anyio.Event()
            if await self.tick():
                continue
            # Postponed work (an upgrade to undo, an import's audio that had to wait) is
            # looked at again even without a wake-up.
            with anyio.move_on_after(IDLE_SECONDS):
                await self._wake.wait()

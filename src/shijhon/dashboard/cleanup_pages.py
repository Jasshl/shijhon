"""The Cleanup page: its settings, saved audio and the cleanup's dry run."""

from __future__ import annotations

import logging
import os
import time
from typing import Any

from markupsafe import Markup
from starlette.requests import Request
from starlette.responses import Response

from shijhon.cleanup import PreviewFailed, why_failed
from shijhon.dashboard import cleanup as cleaning
from shijhon.dashboard import sections
from shijhon.dashboard.auth import Session, same
from shijhon.dashboard.core import DOWNLOAD_LIMITS, DashboardCore, Flash, _saved, printable
from shijhon.dashboard.saved import effective
from shijhon.dashboard.times import day, hm

log = logging.getLogger(__name__)


CONFIRM_SECONDS = 900.0  # how long the cleanup's confirmation stands (from its dry run)


def _widens(candidate: Any, applying: Any) -> bool:
    """Whether cleanup settings let it take out more than those that apply: switched on,
    or while on fewer days or another kind of release."""
    if candidate.mode != "on":
        return False
    if applying.mode != "on":
        return True
    return (
        candidate.unused_days < applying.unused_days
        or (candidate.catalog_albums and not applying.catalog_albums)
        or (candidate.fills and not applying.fills)
    )


class CleanupPages(DashboardCore):
    # --- cleanup (placeholders by origin, the cleanup, downloaded audio) -------------------

    async def cleanup_page(
        self,
        request: Request,
        session: Session,
        *,
        section: str = "",
        form: dict[str, str] | None = None,
        problems: dict[str, sections.Problem] | None = None,
        confirm: cleaning.Preview | None = None,
        nonce: str = "",
        switching: bool = True,
        status_code: int = 200,
    ) -> Response:
        """A cheap view: Shijhon's own records and the last check's result; it never
        reads Navidrome's database."""
        assert self.saved is not None and self.store is not None
        services = self.services
        cleanup = services.cleanup if services is not None else None
        saved = await self.saved.all()
        flash = self._flash_for(session, "cleanup")
        just_saved = list(flash.keys) if flash else None

        def rows(of: str) -> list[tuple[Any, list[dict[str, Any]]]]:
            mine = section == of
            return sections.rows(
                of,
                self.host.configured,
                saved,
                addon_names=[],
                form=form if mine else None,
                problems=problems if mine else None,
                just_saved=just_saved if flash and flash.part == of else None,
                date=day,
                locked=self.host.locked,
            )

        downloads = [
            row for _, group in rows("delivery") for row in group if row["name"] in DOWNLOAD_LIMITS
        ]
        labels = {f.key: (f.id, f.meta.label) for f in sections.fields_of(section or "cleanup")}
        # The newer of the daily check and the dashboard's dry run is listed; the daily
        # check's outcome stays said when a dry run is newer.
        daily = cleanup.last if cleanup is not None else None
        manual = cleanup.last_dry_run if cleanup is not None else None
        swept = daily
        if (
            manual is not None
            and manual.listed is not None
            and (daily is None or daily.listed is None or manual.listed.at > daily.listed.at)
        ):
            swept = manual
        listed = cleaning.rows(swept) if swept is not None else []
        text = request.query_params.get("page", "1")
        shown, page_number, pages = cleaning.page_of(
            listed, int(text) if text.isdigit() and len(text) < 7 else 1
        )
        expiry = services.download_first.expiry if services is not None else None
        running = self.running or self.host.configured
        context: dict[str, Any] = {
            "flash": flash,
            "notices": [
                (labels[k][0], labels[k][1], p.notice)
                for k, p in (problems or {}).items()
                if k in labels
            ],
            "form_for": section,
            "problem": self.problems.get("cleanup"),
            "overview": await cleaning.overview(self.store),
            "cleanup": cleanup,
            "can_list": cleanup is not None and cleanup.can_list,
            "mode": cleanup.mode if cleanup is not None else running.cleanup.mode,
            "swept": swept,
            "listing": swept.listed if swept is not None else None,
            "daily": daily if swept is not daily else None,
            "daily_counts": cleaning.counts(cleaning.rows(daily)) if daily is not None else None,
            "failed": cleanup.failed if cleanup is not None else None,
            "nonce": nonce,
            "switching": switching,
            "delivery_problem": self.problems.get("delivery"),
            "listed": shown,
            "counts": cleaning.counts(listed),
            "total": len(listed),
            "page": page_number,
            "pages": pages,
            "first": (page_number - 1) * cleaning.PAGE + 1,
            "last": min(len(listed), page_number * cleaning.PAGE),
            "next_dry_run": cleaning.next_dry_run(cleanup) if cleanup is not None else None,
            "settings": [row for _, group in rows("cleanup") for row in group],
            "downloads": downloads,
            "kept_gb": (
                round(expiry.kept_bytes / 2**30, 2)
                if expiry is not None and expiry.kept_bytes is not None
                else None
            ),
            "limits": running.delivery,
            "confirm": confirm,
            "confirm_form": [
                (k, v) for k, v in (form or {}).items() if k not in ("csrf", "confirm")
            ]
            if confirm is not None
            else [],
        }
        return await self._render(
            "cleanup.html", session=session, current="cleanup", status_code=status_code, **context
        )

    async def cleanup_save(self, request: Request, session: Session) -> Response:
        """The cleanup's settings, or the downloaded audio's limits. A change that lets the
        cleanup take out more - switching it on, or while it is on fewer days or more kinds
        of release - first shows what its next check would take out (a dry run with the
        settings sent), and is saved only when that is confirmed: by this session, for
        those settings, the dry run done."""
        assert self.saved is not None
        form: dict[str, str] = request.state.form
        section = "cleanup" if request.url.path.endswith("/settings") else "delivery"
        if section == "delivery":  # this page's delivery settings only (and their removal)
            form = {
                k: v
                for k, v in form.items()
                if k.removesuffix(sections.CLEAR) in DOWNLOAD_LIMITS or k == "csrf"
            }
            submitted, written, _ = await self._save(session, section, form, whole=False)
            return await self._cleanup_saved(request, session, section, form, submitted, written)
        async with self._cleanup_saves:  # the check and the save together
            asked, key, switching = await self._cleanup_asks(session, form)
            if asked is None:
                submitted, written, _ = await self._save(session, section, form)
        if asked is not None:
            # A dry run with the settings sent - outside the lock: switching the cleanup
            # off never waits behind one - then its confirmation, bound to them.
            preview = await self._cleanup_preview(asked)
            nonce = ""
            if preview.listing is not None:  # only a dry run shown can be confirmed
                nonce = os.urandom(16).hex()
                shown = min(time.time(), preview.listing.at)  # (one kept a few minutes)
                self._confirmations[session.token_hash] = (nonce, key, shown)
                if len(self._confirmations) > 1000:
                    self._confirmations.pop(next(iter(self._confirmations)))
            return await self.cleanup_page(
                request, session, section="cleanup", form=form, confirm=preview, nonce=nonce,
                switching=switching,
            )  # fmt: skip
        return await self._cleanup_saved(request, session, section, form, submitted, written)

    async def _cleanup_asks(
        self, session: Session, form: dict[str, str]
    ) -> tuple[Any, tuple[Any, ...], bool]:
        """(the settings sent, when they let the cleanup take out more and were not
        confirmed for this session: to be asked first - else None; their key; whether they
        switch it on). A confirmation is used once."""
        assert self.saved is not None
        saved = await self.saved.all()
        submitted = await sections.submit(
            "cleanup", self.host.configured, saved, form, addon_names=[], locked=self.host.locked
        )
        applying = effective(self.host.configured, saved, locked=self.host.locked)[0].cleanup
        candidate: Any = submitted.candidate
        if submitted.problems or candidate is None or not _widens(candidate, applying):
            return None, (), False
        key = (candidate.mode, candidate.unused_days, candidate.catalog_albums, candidate.fills)
        asked = self._confirmations.pop(session.token_hash, None)
        if (
            asked is not None
            and same(form.get("confirm", ""), asked[0])
            and asked[1] == key
            and time.time() - asked[2] < CONFIRM_SECONDS
        ):
            return None, key, False  # confirmed: saved now
        return candidate, key, applying.mode != "on"

    async def _cleanup_saved(
        self,
        request: Request,
        session: Session,
        section: str,
        form: dict[str, str],
        submitted: sections.Submitted,
        written: sections.Written | None,
    ) -> Response:
        if written is None:
            return await self.cleanup_page(
                request,
                session,
                section=section,
                form=form,
                problems=submitted.problems,
                status_code=400,
            )
        words = ""
        cleanup = self.services.cleanup if self.services is not None else None
        if section == "cleanup" and "mode" in written.changed:
            mode = str(getattr(submitted.candidate, "mode", ""))
            if cleanup is not None and not cleanup.can_list and mode != "off":
                words = (
                    "Saved, but nothing is checked or taken out: Shijhon needs the usage"
                    " export ([navidrome] usage_export_path) to see who uses what."
                )
            elif mode == "on":
                words = "The cleanup is on: its next check takes out the releases unused by then."
            elif mode == "dry_run":
                words = "The cleanup is a dry run: its next check lists what it would take out."
            else:
                words = "The cleanup is off: nothing is listed or taken out."
            log.info("dashboard: %s set the cleanup %s", printable(session.username), mode)
        self._remember(
            session,
            Flash(
                "cleanup",
                keys=tuple(written.changed),
                status=_saved(written),
                words=words,
                part=section,
                tone="info",
            ),
        )
        return self._see("/cleanup")

    async def _cleanup_preview(self, candidate: Any) -> cleaning.Preview:
        """What a check with the settings sent would take out now (the library is not
        written; bounded: it goes on in the background when slow)."""
        services = self.services
        cleanup = services.cleanup if services is not None else None
        if cleanup is None or not cleanup.can_list:
            return cleaning.Preview(
                problem="Shijhon can't see who uses what without the usage export"
                " ([navidrome] usage_export_path): set it first, then switch the cleanup on"
                " here."
            )
        try:
            listing = await cleanup.preview(
                unused_days=candidate.unused_days,
                catalog_albums=candidate.catalog_albums,
                fills=candidate.fills,
                wait=cleaning.PREVIEW_SECONDS,
            )
        except PreviewFailed as exc:  # said on the page: nothing is saved
            return cleaning.Preview(problem=f"The dry run failed ({exc}); the log says more.")
        except Exception as exc:
            log.warning("cleanup preview failed: %s", type(exc).__name__)
            return cleaning.Preview(problem=f"The dry run failed ({type(exc).__name__}).")
        if listing is None:
            return cleaning.Preview(
                problem="The dry run is taking a while (or another is running): it goes on,"
                " and saving these settings again in a minute shows what it found."
            )
        if listing.refused:  # by this database nothing is taken out: not switched on
            return cleaning.Preview(problem=f"Nothing would be taken out: {listing.refused}.")
        return cleaning.Preview(listing)

    async def cleanup_check(self, request: Request, session: Session) -> Response:
        """Run a dry run now (paced: one at a time, one a minute), in the background."""
        services = self.services
        cleanup = services.cleanup if services is not None else None

        def note(words: str, tone: str = "info") -> Response:
            self._remember(session, Flash("cleanup", words=words, tone=tone))
            return self._see("/cleanup")

        if cleanup is None or not cleanup.can_list:
            return note(
                "Nothing can be listed: Shijhon needs the usage export ([navidrome]"
                " usage_export_path) to see who uses what.",
                "error",
            )
        if cleanup.checking_since is not None:
            return note("A check is under way: its result shows here when it is done.")
        wait = cleaning.next_dry_run(cleanup)
        if wait is not None:
            return note(
                Markup("A dry run ran a moment ago: another can start at {}.").format(hm(wait))
            )

        async def run() -> None:
            try:
                done = await cleanup.dry_run()
            except Exception as exc:
                log.warning("cleanup (dry run from the dashboard) failed: %s", why_failed(exc))
                return
            if done is not None and done.listed is not None and not done.refused:
                unused = done.listed.unused
                log.info(
                    "cleanup (dry run from the dashboard): %d release(s) would be taken out"
                    " (%d placeholders); %d in use kept; %d not due yet",
                    len(unused),
                    sum(len(c.songs) for c in unused),
                    len(done.listed.due) - len(unused),
                    done.listed.waiting,
                )

        cleanup.manual_at = time.time()  # paced from the press (the run sets it again)
        if not self.host.try_spawn(run):
            return note("Shijhon is stopping; nothing done.", "error")
        log.info("dashboard: %s ran the cleanup's dry run", printable(session.username))
        return note("Checking what the cleanup would take out now. Reload in a moment to see it.")

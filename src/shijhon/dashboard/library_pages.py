"""The Library page: completing albums, its lists and actions, and the server status
agents read.
"""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Awaitable, Callable, Iterator
from typing import Any
from urllib.parse import urlencode, urlsplit

import anyio
from markupsafe import Markup
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response

from shijhon import __version__
from shijhon.catalog.base import CatalogError
from shijhon.cleanup import NO_USAGE
from shijhon.dashboard import library, sections, status
from shijhon.dashboard.addon_pages import AddonPages
from shijhon.dashboard.auth import Session
from shijhon.dashboard.core import HEADERS, Flash, Refused, _saved, printable
from shijhon.dashboard.settings_pages import SettingsPages
from shijhon.dashboard.times import day, instant, when
from shijhon.fill.fills import FILES_CHANGED, FILES_KEPT, Changed, ChoiceRefused, InUse
from shijhon.fill.repair import inspect_album
from shijhon.navidrome.client import NavidromeError
from shijhon.navidrome.usage import NotFresh
from shijhon.placeholders.engine import MaterializeError

log = logging.getLogger(__name__)


STATUS_SECONDS = 8.0  # an agent's server status waits this long for the checks it shares


async def _describe_gaps(fills: Any, rows: list[library.LookRow]) -> None:
    """Check only the visible page against Navidrome. No catalog calls on page load."""
    limit = anyio.CapacityLimiter(4)

    async def describe(row: library.LookRow) -> None:
        async with limit:
            try:
                gaps = await inspect_album(
                    fills.store, fills.navidrome, row.album_id, row.changed_ref
                )
            except (NavidromeError, ValueError, TypeError, KeyError):
                return
            if gaps is None:
                return
            row.present, row.owned = len(gaps.present), gaps.owned
            row.missing = gaps.titles
            n = len(gaps.missing)
            row.question = f"{n} missing song{'s' if n != 1 else ''}" if n else "Originals found"
            row.sentence = gaps.blocked
            if not gaps.blocked:
                row.action = "repair_missing"
                row.snapshot = gaps.state
                row.sentence = "Only the missing songs will be added from the catalog."
            elif n:
                row.action = ""

    with anyio.move_on_after(2):
        async with anyio.create_task_group() as group:
            for row in rows:
                if row.changed_ref:
                    group.start_soon(describe, row)


def _library_search(text: str) -> str:
    """A search of the Library page's lists as it is kept in links and forms."""
    return " ".join(text[: library.SEARCH_LENGTH].split())


# The Library page's lists: the query parameter of each one's page, and its anchor.
_LIBRARY_PAGES = {"look": "look", "completed": "completed", "notdone": "notdone"}


_LIBRARY_ANCHORS = {"look": "look", "completed": "completed", "notdone": "not-completed"}


# The lists as an agent names them.
_AGENT_LISTS = {"look": "needs_a_look", "completed": "completed", "notdone": "not_completed"}


# Why an action does not fit an album.
_NOT_FOR = {
    "change_edition": "Change edition is for completed albums.",
    "dont_complete": "Don't complete is for completed albums and albums that need a look.",
    "check_again": "Check again is for albums that are not completed or need a look.",
    "complete_again": "Complete again is for albums an administrator chose not to complete.",
}


def _page_number(text: str) -> int:
    return int(text) if text.isdigit() and len(text) < 7 else 1


def _release_id(ref: str) -> str:
    return ref.partition(":")[2] or ref


def _library_back(form: dict[str, str], pages: str, anchor: str | None) -> str:
    """Where a Library action returns to: the list it came from, at its page, under the
    search and filter it was shown with."""
    search = _library_search(form.get("q", ""))
    found = {"q": search} if search else {}
    if form.get("changeable") == "1":
        found["changeable"] = "1"
    number = form.get("page", "1")
    found[pages] = number if number.isdigit() and len(number) < 7 else "1"
    return f"/library?{urlencode(found)}#{anchor or 'albums'}"


def _plain_page(url: Any) -> str | None:
    """An add-on's sign-in page as an agent may be told it: an http(s) page address without
    a query string, a fragment or a user part - what such parts carry is not for an agent.
    Any other is left out (the Add-ons page links it)."""
    if not isinstance(url, str) or len(url) > 2048:
        return None
    try:
        parts = urlsplit(url)
        named = parts.hostname
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not named:
        return None
    if parts.query or parts.fragment or "?" in url or "#" in url or "@" in parts.netloc:
        return None
    return url


def _wall(until: float, clock: Callable[[], float]) -> float:
    """A time on another clock (a monotonic one) as wall-clock time."""
    return time.time() + (until - clock())


class LibraryPages(AddonPages, SettingsPages):
    # --- library (completing partly owned albums) ------------------------------------------

    async def library_page(
        self,
        request: Request,
        session: Session,
        *,
        form: dict[str, str] | None = None,
        problems: dict[str, sections.Problem] | None = None,
        status_code: int = 200,
    ) -> Response:
        assert self.saved is not None and self.store is not None
        services = self.services
        fills = services.fills if services is not None else None
        passing = services.library_pass if services is not None else None
        cleanup = services.cleanup if services is not None else None
        saved = await self.saved.all()
        # The lists alone (the page's script: a search as it is typed, an action's
        # progress) show no notice, so none is used up by them.
        lists_only = request.query_params.get("part") == "lists"
        flash = None if lists_only else self._flash_for(session, "library")
        groups = sections.rows(
            "fill",
            self.host.configured,
            saved,
            addon_names=[],
            form=form,
            problems=problems,
            just_saved=list(flash.keys) if flash else None,
            date=day,
            locked=self.host.locked,
        )
        by_name = {row["name"]: row for _, rows in groups for row in rows}
        # "Advanced settings": its own form; open at a setting a search result links to.
        show = request.query_params.get("show", "")
        _, fold = sections.folded(
            groups, problems=problems, linked=frozenset({show} if show else ())
        )
        labels = {f.key: (f.id, f.meta.label) for f in sections.fields_of("fill")}
        numbers = {
            name: _page_number(request.query_params.get(param, "1"))
            for name, param in _LIBRARY_PAGES.items()
        }
        search = _library_search(request.query_params.get("q", ""))
        changeable_only = request.query_params.get("changeable") == "1"

        def page_url(name: str, number: int) -> str:
            """The page with one list at another of its pages (the search, the filter and
            the other lists' pages kept)."""
            found = {"q": search} if search else {}
            if changeable_only:
                found["changeable"] = "1"
            for other, param in _LIBRARY_PAGES.items():
                if other != name and numbers[other] > 1:
                    found[param] = str(numbers[other])
            found[_LIBRARY_PAGES[name]] = str(number)
            return "?" + urlencode(found)

        context: dict[str, Any] = {
            "q": search,
            "changeable_only": changeable_only,
            "page_url": page_url,
            "batch": self.jobs.shown_batch(),
            "bulk": library.BULK,
            "fills_on": fills is not None,
            "main": by_name["enabled"],
            "fold": fold,
            "flash": flash,
            "notices": [
                (labels[k][0], labels[k][1], p.notice) for k, p in (problems or {}).items()
            ],
            "problem": self.problems.get("fill"),
            "form_for": (form or {}).get("form", ""),
            "jobs": self.jobs.recent(session.token_hash),
            "numbers": numbers,
        }
        if fills is not None:
            scope = fills.scope
            can_take_out = cleanup is not None and cleanup.usage is not None
            # One read of the database for the rows this page shows and for what its
            # forms stand for: each list as shown is kept for the actions on several
            # albums, and its form carries the token, never the albums themselves.
            lists = await library.read(
                self.store,
                scope,
                search,
                changeable_only=changeable_only,
                can_take_out=can_take_out,
                pages=numbers,
            )
            look, look_total, numbers["look"] = library.look_rows(lists, numbers["look"])
            notdone, notdone_total, numbers["notdone"] = library.not_done_rows(
                lists, numbers["notdone"]
            )
            shown, _, _ = lists.page("completed", numbers["completed"])
            filled_refs = [
                lists.editions[str(row["album_id"])]["ref"]
                for row in shown
                if row["filled"] and str(row["album_id"]) in lists.editions
            ]
            filled_refs.extend(row.changed_ref for row in look if row.changed_ref)
            uses = await services.engine.known_uses(filled_refs) if services is not None else {}
            completed, completed_total, numbers["completed"] = library.completed_rows(
                lists, numbers["completed"], uses
            )
            selections = {}
            for name in library.BULK:
                listed = lists.shown(name)
                token = self.jobs.selections.issue(session.token_hash, name, listed)
                selections[name] = {"token": token, "albums": listed}
            context["selections"] = selections
            # Albums whose old release is out and whose chosen one is not in yet.
            context["replacing"] = await self._replacing(fills)
            albums: set[str] | None = None
            for row in completed:  # (named from Shijhon's own records)
                if row.refs:
                    self.describer.remember(row.refs[0], row.edition)
            # The background check's own cached catalog, when there is one (not the
            # listeners' cache); nothing is asked while the catalog rests after errors.
            own = getattr(getattr(passing, "matcher", None), "catalog", None)
            describing = getattr(own, "inner", None) or (services.catalog if services else None)

            async def count() -> None:
                nonlocal albums
                # The lists alone (a search as it is typed, an action's progress every
                # two seconds) do not show the counts above them: not read.
                if not lists_only:
                    albums = await self._library_albums()

            async def describe() -> None:
                # The other editions a completed album offers; what is not described within
                # the wait is described in the background: the next view has it. The lists
                # alone wait a moment only, so a search as it is typed is not held up.
                if not fills.resting:
                    await self.describer.describe(
                        describing,
                        [ref for row in completed for ref in row.refs[1:]],
                        wait=library.LISTS_DESCRIBE_SECONDS if lists_only else None,
                        spawn=self.host.try_spawn,
                    )

            async with anyio.create_task_group() as group:
                group.start_soon(count)
                group.start_soon(describe)
                group.start_soon(_describe_gaps, fills, look)

            context["auto_repair"] = bool(
                passing and passing.track_lists and passing.track_lists.enabled
            )
            for gap in look:
                gap.can_remove = bool(
                    gap.changed_ref
                    and gap.present
                    and gap.owned
                    and gap.missing
                    and can_take_out
                    and not uses.get(gap.changed_ref)
                )

            def held(row: library.CompletedRow) -> str:
                """Why the row's actions cannot be chosen now, when its edition is not
                fixed by a use ("": they can, or the row says it is fixed)."""
                if row.catalog_only:
                    return "All songs are from the catalog."
                if row.added and not row.uses and not can_take_out:
                    return (
                        "Shijhon can't see whether its added songs were used: the cleanup's"
                        " usage records are not set up."
                    )
                return ""

            def view(name: str, items: list[Any], total: int) -> dict[str, Any]:
                number = numbers[name]
                return {
                    "items": items,
                    "total": total,
                    "page": number,
                    "pages": max(1, -(-total // library.PAGE)),
                    "first": (number - 1) * library.PAGE + 1,
                    "last": min(total, number * library.PAGE),
                }

            context.update(
                look=view(
                    "look",
                    [
                        {
                            "row": row,
                            "job": self.jobs.running(row.album_id),
                            "result": self.jobs.latest(row.album_id) if row.changed_ref else None,
                        }
                        for row in look
                    ],
                    look_total,
                ),
                completed=view(
                    "completed",
                    [
                        {
                            "row": row,
                            "options": [
                                (ref, self.describer.label(ref) or f"Release {_release_id(ref)}")
                                for ref in row.refs[1:]
                            ],
                            "held": held(row),
                            # The edition is fixed once someone used an added song.
                            "fixed": library.fixed_reason(row.uses)
                            if row.added and row.uses
                            else "",
                            "job": self.jobs.running(row.album_id),
                        }
                        for row in completed
                    ],
                    completed_total,
                ),
                notdone=view(
                    "notdone",
                    [{"row": row, "job": self.jobs.running(row.album_id)} for row in notdone],
                    notdone_total,
                ),
                jobs_running=self.jobs.any_running(),
                counts=None if lists_only else await library.counts(self.store, scope, albums),
                albums=len(albums) if albums is not None else None,
                running=self._pass_running(passing),
                resting=_wall(fills.resting_until, fills.clock) if fills.resting else None,
                interval=(passing.interval_seconds / 3600) if passing is not None else 0,
                track_lists=await library.track_lists(self.store)
                if not lists_only
                and passing is not None
                and passing.track_lists is not None
                and passing.track_lists.enabled
                else None,
            )
        return await self._render(
            "_library_lists.html" if lists_only else "library.html",
            session=session,
            current="library",
            status_code=status_code,
            **context,
        )

    async def _library_albums(self) -> set[str] | None:
        """The library's owned albums (Navidrome's list, kept ten minutes; a failure half a
        minute)."""
        services = self.services
        if services is None or self.store is None:
            return None
        if self._albums is not None:
            at, found = self._albums
            if time.time() - at < (600 if found is not None else 30):
                return found
        found = await library.library_albums(services.navidrome, self.store)
        self._albums = (time.time(), found)
        return found

    def _pass_running(self, passing: Any) -> dict[str, Any] | None:
        """The background check's run under way (its ``running`` flag): albums done and to
        do, and about how long it has left; ``moving``: its count moved in the last minutes
        (a run waiting, e.g. for the catalog's rest, does not)."""
        if passing is None or not getattr(passing, "running", False):
            return None
        done, todo = getattr(passing, "progress", (0, 0))
        if not todo or done >= todo:
            return None
        now = time.time()
        if self._progress is None or self._progress[0] != (done, todo):
            self._progress = ((done, todo), now)
        moving = now - self._progress[1] < 180
        pace = getattr(getattr(passing.matcher, "catalog", None), "per_second", None) or 1.0
        minutes = round((todo - done) * 3 / pace / 60)  # about three requests an album
        return {"done": done, "todo": todo, "minutes": max(1, minutes), "moving": moving}

    async def library_save(self, request: Request, session: Session) -> Response:
        """The main switch, or the advanced settings of completing albums."""
        form: dict[str, str] = request.state.form
        submitted, written, _ = await self._save(session, "fill", form)
        if written is None:
            return await self.library_page(
                request, session, form=form, problems=submitted.problems, status_code=400
            )
        words = ""
        if "enabled" in written.changed:
            words = (
                "Albums are completed once Shijhon restarts."
                if getattr(submitted.candidate, "enabled", True)
                else "Albums are no longer completed once Shijhon restarts. Songs already"
                " added stay in your library; the other albums show only your songs."
            )
        self._remember(
            session,
            Flash(
                "library",
                keys=tuple(written.changed),
                status=_saved(written),
                words=words,
                part=form.get("form", ""),
                tone="info",
            ),
        )
        return self._see("/library")

    async def library_album(self, request: Request, session: Session) -> Response:
        """One album's action from one of the page's lists."""
        services = self.services
        fills = services.fills if services is not None else None
        form: dict[str, str] = request.state.form
        name = form.get("list", "")
        back = _library_back(form, _LIBRARY_PAGES.get(name, "look"), _LIBRARY_ANCHORS.get(name))
        if fills is None:
            raise Refused(PlainTextResponse("Completing albums is off.\n", 409, headers=HEADERS))
        settled = await self.settle_album(
            fills,
            request.path_params["album"],
            form.get("action", ""),
            form.get("release", ""),
            printable(session.username),
            expected=form.get("state") or None,
            snapshot=form.get("snapshot", ""),
        )
        self._remember(session, Flash("library", words=settled.words, tone=settled.tone))
        return self._see(back)

    async def _album_row(self, fills: Any, album_id: str) -> Any:
        """The album's match, with the release it is filled from (None: not filled)."""
        assert self.store is not None
        return await self.store.fetchone(
            "SELECT COALESCE(NULLIF(m.title,''),r.title) AS title,"
            " COALESCE(NULLIF(m.artist,''),r.artist) AS artist,"
            " m.outcome, m.reason, m.candidates, m.release_ref,"
            " m.picked, (SELECT r.ref FROM releases r WHERE r.owned_album_id = m.album_id"
            " ORDER BY r.created_at DESC LIMIT 1) AS filled_ref"
            " FROM album_matches m LEFT JOIN releases r ON r.ref=m.release_ref"
            " WHERE m.album_id = ? AND m.scope = ?",
            [album_id, fills.scope],
        )

    async def settle_album(
        self,
        fills: Any,
        album_id: str,
        action: str,
        ref: str,
        who: str,
        *,
        authorize: Callable[[], Awaitable[None]] | None = None,
        expected: str | None = None,
        snapshot: str = "",
    ) -> library.Settled:
        """One album's Change edition (to the named release), Don't complete, Check again
        or Complete again: the Library page's action, and an administrator's agent's.
        Don't complete of an album nothing was added to is done at once; the others run in
        the background (``Settled.job``). The action for several albums runs the same
        ``_dont`` and ``_again``. ``who``: for the log. ``expected``: the match's state as
        the page showed it (``fills.match_state``): a match changed since is left as it is.
        ``authorize`` (an agent's): asked again before the background work starts, where
        files are written, and after every wait immediately before a decision is recorded
        (``Fills.guard_decisions``); it refuses with a ``MaterializeError`` whose reason
        says why, and the action then ends with it, leaving that decision as it was."""
        services = self.services
        cleanup = services.cleanup if services is not None else None
        repair_action = action in ("repair_missing", "keep_as_is", "review_again")
        if action not in library.ACTIONS and not (repair_action and authorize is None and expected):
            return library.Settled(
                "Choose Change edition, Don't complete, Check again or Complete again.", "error"
            )
        found = await self._album_row(fills, album_id)
        if found is None:
            return library.Settled("Shijhon has no match for that album.", state="gone")
        name = f"{found['artist'] or 'Unknown artist'} \u2013 {found['title'] or 'Unknown album'}"
        filled = found["filled_ref"] is not None
        changed_files = found["outcome"] == "review" and found["reason"] == FILES_CHANGED
        # (A completed album whose own files changed needs a look: its actions are those.)
        outcome = "filled" if filled and not changed_files else str(found["outcome"])
        if library.is_part(found["reason"] or "") and not filled:
            return library.Settled(
                f"{name} is part of another album's release: act on that album.",
                "error",
                "refused",
            )
        kept = found["outcome"] == "review" and found["reason"] == FILES_KEPT
        if repair_action or kept:
            if (
                not repair_action
                or not filled
                or not (kept if action == "review_again" else changed_files)
            ):
                return library.Settled(
                    f"{name} has changed. Reload the library.", "error", "refused"
                )
        elif outcome not in library.ACTIONS[action]:
            return library.Settled(f"{name}: {_NOT_FOR[action]}", "error", "refused")
        if action in ("check_again", "complete_again", "repair_missing") and fills.resting:
            until = when(_wall(fills.resting_until, fills.clock))
            return library.Settled(
                Markup(
                    "{} is not checked again now: the catalog is resting after errors."
                    " Try again after {}."
                ).format(name, until),
                "error",
                "resting",
            )
        if action == "change_edition":
            refs = [found["release_ref"], *(found["candidates"] or "").split(",")]
            current = found["filled_ref"] or found["release_ref"]
            if not ref or ref not in refs or ref == current:
                return library.Settled(
                    f"{name}: choose one of the other editions listed for it.", "error", "refused"
                )
            if filled and (cleanup is None or cleanup.usage is None):
                return library.Settled(f"{name}: {NO_USAGE}.", "error", "refused")
        if action == "dont_complete" and filled and (cleanup is None or cleanup.usage is None):
            return library.Settled(f"{name}: {NO_USAGE}.", "error", "refused")
        # Claimed before anything is awaited: one action at a time for an album.
        job = self.jobs.claim(album_id, name, action)
        if job is None:
            return library.Settled(
                f"{name} is busy with the last action; wait for its result.", state="busy"
            )

        @contextlib.contextmanager
        def guarded() -> Iterator[None]:
            """An agent's action, carried out only while it may still act: asked again
            where files are written (the engine) and immediately before a decision is
            recorded (the fills), after every wait."""
            if authorize is None or services is None:
                yield
                return
            with services.engine.guard_writes(authorize), fills.guard_decisions(authorize):
                yield

        if action in ("keep_as_is", "review_again"):
            try:
                await fills.keep_as_is(album_id, reopen=kept, expected=expected)
            except ChoiceRefused:
                return library.Settled(
                    f"{name} has changed. Reload the library.", "error", "refused"
                )
            finally:
                self.jobs.drop(job)
            message = (
                f"{name} is back in Needs a look."
                if kept
                else f"Kept {name} as is. You can review it again under Not completed."
            )
            return library.Settled(message, "ok", "done")

        if action == "dont_complete" and not filled:
            try:
                with guarded():
                    await self._dont(fills, cleanup, job, expected=expected)
            finally:
                self.jobs.drop(job)  # answered here: nothing to show later
            if not job.ok:
                return library.Settled(job.message, "error", "refused")
            log.info("dashboard: %s chose not to complete %s", who, printable(name))
            return library.Settled(job.message, "ok", "done")

        label = self.describer.label(ref) or ref

        async def work() -> None:
            """The action in the background; an agent's is asked about before it starts too."""
            if authorize is not None:
                try:
                    await authorize()
                except MaterializeError as exc:
                    self.jobs.finish(job, ok=False, message=f"{name}: {exc.reason}; nothing done.")
                    return
            with guarded():
                if action == "repair_missing":
                    await self._repair(fills, job, expected, snapshot)
                elif action == "change_edition":
                    await self._change(fills, cleanup, job, ref, label, expected=expected)
                elif action == "dont_complete":
                    await self._dont(fills, cleanup, job, expected=expected, writes=True)
                else:
                    await self._again(fills, job, expected=expected)

        if action == "repair_missing":
            words = f"Checking the missing songs on {name} against the catalog."
        elif action == "change_edition":
            log.info("dashboard: %s chose %s for %s", who, ref, printable(name))
            words = f"Changing {name} to {label}."
            if filled:
                words += " Its added songs are taken out first; this can take a few minutes."
        elif action == "dont_complete":
            log.info("dashboard: %s chose not to complete %s", who, printable(name))
            words = (
                f"Taking the songs added to {name} out again, if nobody has used them. This"
                " can take a minute."
            )
        else:
            log.info("dashboard: %s asked to check %s again", who, printable(name))
            words = f"Checking {name} again. No songs are added until one is used."
        if not self.host.try_spawn(work):
            self.jobs.finish(job, ok=False, message=f"{name}: Shijhon is stopping; nothing done.")
            return library.Settled(
                f"{name}: Shijhon is stopping; nothing done.", "error", "stopping"
            )
        return library.Settled(words, state="started", job=job)

    async def _repair(
        self, fills: Any, job: library.Job, expected: str | None, snapshot: str
    ) -> None:
        refresh = self.services.refresh if self.services else None
        try:
            if refresh is None:
                raise ChoiceRefused("the catalog is unavailable")
            async with self.jobs.one_write:
                added = await fills.repair_missing(
                    job.album_id, refresh, expected=expected, snapshot=snapshot
                )
        except (ChoiceRefused, MaterializeError) as exc:
            job.changed = isinstance(exc, Changed)
            detail = exc.reason.rstrip(".")
            self.jobs.finish(
                job,
                ok=False,
                message=f"Couldn't repair {job.title}. {detail[:1].upper() + detail[1:]}.",
            )
        except (CatalogError, NavidromeError) as exc:
            source = "Navidrome" if isinstance(exc, NavidromeError) else "the catalog"
            self.jobs.finish(
                job,
                ok=False,
                message=f"Couldn't verify {job.title} with {source}. Try again later.",
            )
        except BaseException as exc:
            self.jobs.finish(
                job,
                ok=False,
                message=f"Couldn't repair {job.title}. Check the library before retrying.",
            )
            if not isinstance(exc, Exception):
                raise
            log.exception("dashboard: repairing %s failed", printable(job.title))
        else:
            songs = "1 missing song" if added == 1 else f"{added} missing songs"
            self.jobs.finish(
                job, ok=True, message=f"Replaced {songs} on {job.title} from the catalog."
            )

    async def album_lists(self, fills: Any, name: str, page: int) -> dict[str, Any]:
        """One page of one of the Library page's lists, in plain values for an
        administrator's agent: each album, its state, and the actions it offers, with the
        other editions a completed album could change to, described as the page describes
        them."""
        assert self.store is not None
        services = self.services
        numbers = {list_name: 1 for list_name in library.LISTS}
        numbers[name] = page
        # The page's own read of its lists (without a search): one state of the database.
        lists = await library.read(self.store, fills.scope, pages=numbers)
        albums: list[dict[str, Any]] = []
        if name == "look":
            looks, total, page = library.look_rows(lists, page)
            await _describe_gaps(fills, looks)
            for look in looks:
                albums.append(
                    {
                        "album_id": look.album_id,
                        "title": look.title,
                        "artist": look.artist,
                        "owned_songs": look.owned,
                        "question": look.question,
                        "detail": look.sentence,
                        "suggested_action": "check_again" if look.changed_ref else look.action,
                        "actions": ["check_again"]
                        if look.changed_ref and not look.owned
                        else ["check_again", "dont_complete"],
                        **(
                            {"missing_songs": look.missing, "present_songs": look.present}
                            if look.changed_ref
                            else {}
                        ),
                    }
                )
        elif name == "completed":
            shown, _, _ = lists.page("completed", page)
            refs = [
                lists.editions[str(r["album_id"])]["ref"]
                for r in shown
                if r["filled"] and str(r["album_id"]) in lists.editions
            ]
            uses = await services.engine.known_uses(refs) if services is not None else {}
            done, total, page = library.completed_rows(lists, page, uses)
            for row in done:
                if row.refs:
                    self.describer.remember(row.refs[0], row.edition)
            if not fills.resting:  # (nothing is asked while the catalog rests after errors)
                passing = services.library_pass if services is not None else None
                own = getattr(getattr(passing, "matcher", None), "catalog", None)
                describing = getattr(own, "inner", None) or (services.catalog if services else None)
                await self.describer.describe(describing, [r for row in done for r in row.refs[1:]])
            cleanup = services.cleanup if services is not None else None
            # (As the page holds them: songs added that Shijhon cannot check for uses.)
            can_take_out = cleanup is not None and cleanup.usage is not None
            for row in done:
                used = bool(row.uses)
                held = row.catalog_only or not library.changeable(row.added, row.uses, can_take_out)
                albums.append(
                    {
                        "album_id": row.album_id,
                        "title": row.title,
                        "artist": row.artist,
                        "owned_songs": row.owned,
                        "release_tracks": row.tracks,
                        "edition": {
                            "release": row.refs[0] if row.refs else "",
                            "description": row.edition,
                        },
                        "edition_chosen": row.how,
                        "songs_added": row.added,
                        "added_songs_used": used if row.added else False,
                        "other_editions": [
                            {"release": ref, "description": self.describer.label(ref) or ""}
                            for ref in row.refs[1:]
                        ],
                        "also_plays_songs_from": row.parts,
                        "actions": []
                        if held
                        else [
                            *(["change_edition"] if len(row.refs) > 1 else []),
                            "dont_complete",
                        ],
                    }
                )
        else:
            rows_done, total, page = library.not_done_rows(lists, page)
            for item in rows_done:
                albums.append(
                    {
                        "album_id": item.album_id,
                        "title": item.title,
                        "artist": item.artist,
                        "owned_songs": item.owned,
                        "why": item.headline,
                        "detail": item.sentence,
                        "actions": [] if item.action == "review_again" else [item.action],
                    }
                )
        for album in albums:
            job = self.jobs.running(album["album_id"])
            if job is not None:
                album["action_running"] = job.action
        answer: dict[str, Any] = {
            "list": _AGENT_LISTS[name],
            "albums": albums,
            "total": total,
            "page": page,
            "pages": max(1, -(-total // library.PAGE)),
        }
        if name == "notdone":
            answer["note"] = (
                "These albums have no edition to choose and Don't complete is not offered."
                " Review albums kept as is on the Library page. For other albums,"
                " check_again looks for a match now and complete_again undoes Don't complete."
            )
        return answer

    async def album_list_of(self, fills: Any, album_id: str) -> str | None:
        """Which of the Library page's lists holds the album, as an agent names it (None:
        none - it is complete, a part of another album, or Shijhon has no match for it)."""
        found = await self._album_row(fills, album_id)
        if found is None:
            return None
        if found["outcome"] == "review" and found["reason"] == FILES_KEPT:
            return _AGENT_LISTS["notdone"]
        if found["outcome"] == "review" and found["reason"] == FILES_CHANGED:
            return _AGENT_LISTS["look"]  # (songs were added, and its own files changed)
        if found["filled_ref"] is not None or found["outcome"] in ("deferred", "filled"):
            return _AGENT_LISTS["completed"]
        if found["outcome"] == "review" and not library.is_part(found["reason"] or ""):
            return _AGENT_LISTS["look"]
        if found["outcome"] in ("none", "failed", "kept"):
            return _AGENT_LISTS["notdone"]
        return None

    async def server_status(self) -> dict[str, Any]:
        """What Diagnostics says that helps tell a person what needs them, in plain values
        for an administrator's agent. Read-only. No address (but an add-on's sign-in page,
        when that is a plain page address), no token, no setting's value, nothing of any
        account. The checks are Diagnostics' own, at their pace; what does not answer
        within a few seconds is reported as not known."""
        assert self.store is not None and self.saved is not None
        services, store = self.services, self.store
        if services is None:
            raise Refused(PlainTextResponse("Shijhon is starting.\n", 503, headers=HEADERS))
        addons = await services.sources.stored()
        found: dict[str, Any] = {}

        async def navidrome() -> None:
            found["navidrome"] = await status.navidrome_status(services.navidrome)

        async def manifests() -> None:
            await self.checks.check(addons)

        async def catalog() -> None:
            assert self.saved is not None
            found["catalog"] = await self._catalog_status(await self.saved.all())

        with anyio.move_on_after(STATUS_SECONDS):
            async with anyio.create_task_group() as group:
                for work in (navidrome, manifests, catalog):
                    group.start_soon(work)

        def at(moment: float | None) -> str | None:
            return instant(moment) if moment else None

        nd: status.NavidromeStatus | None = found.get("navidrome")
        attention: list[str] = []
        if nd is None:
            navidrome_part: dict[str, Any] = {"state": "not_known"}
        elif not nd.answering:
            navidrome_part = {"state": "not_answering"}
            attention.append("Navidrome does not answer.")
        else:
            navidrome_part = {
                "state": "answering",
                "songs": nd.songs,
                "albums": nd.albums,
                "last_scan": at(nd.last_scan),
            }
        info = found.get("catalog")
        if info is None:
            catalog_part: dict[str, Any] = {"state": "not_known"}
        elif not info["running"] and info["kind"] == "none":
            catalog_part = {"state": "not_chosen"}
        elif not info["running"]:
            catalog_part = {"state": "not_running"}
            attention.append(
                "The catalog is not running: the Catalog page says what it is missing."
                if info["problem"] is not None
                else "The catalog is not running until Shijhon restarts."
            )
        else:
            check = info["check"]
            resting = info["resting"]
            catalog_part = {
                "state": "resting" if resting else "ok" if check is None or check.ok else "failing",
                "checked_at": at(check.at) if check is not None else None,
                "resting_until": at(resting),
            }
            if check is not None and not check.ok:
                # The kind of failure only: a reason is the adapter's own text.
                catalog_part["error"] = (check.error or "").split(":", 1)[0][:40]
                attention.append("The catalog's last check failed.")
            elif resting:
                attention.append("The catalog is resting after errors.")
        listed = []
        for addon in addons:
            health = self._health(addon)
            item: dict[str, Any] = {"name": addon.name, "state": health["state"]}
            if health["state"] == "needs_sign_in":
                page = _plain_page(health["link"])
                if page is not None:
                    item["sign_in_page"] = page
                attention.append(f"The add-on {addon.name} needs its operator to sign in.")
            elif health["state"] in ("failing", "manifest_unreachable"):
                attention.append(f"The add-on {addon.name} is not working.")
            listed.append(item)
        fills = services.fills
        look = await library.look_count(store, fills.scope) if fills is not None else 0
        if look:
            needs = "albums need" if look != 1 else "album needs"
            attention.append(f"{look:,} {needs} a look on the Library page.")
        cleanup = services.cleanup
        running = self.running or self.host.configured
        swept = cleanup.last if cleanup is not None else None
        failed = cleanup.failed if cleanup is not None else None
        cleanup_part: dict[str, Any] = {
            "mode": cleanup.mode if cleanup is not None else running.cleanup.mode,
            "last_check": at(swept.listed.at)
            if swept is not None and swept.listed is not None
            else None,
            "next_check": at(cleanup.next_at) if cleanup is not None else None,
        }
        if swept is not None:
            cleanup_part.update(
                releases_taken_out=len(swept.removed),
                failed=swept.failed,
                stopped=bool(swept.stopped or swept.refused),
            )
        checked = swept.listed.at if swept is not None and swept.listed is not None else 0.0
        if failed and failed[0] > checked:  # (a check since then went through)
            cleanup_part["last_failure"] = at(failed[0])
            attention.append("The cleanup's last check failed: the Cleanup page says more.")
        pending = await self._pending()
        if pending:
            attention.append("Saved settings wait for a restart of Shijhon.")
        return {
            "versions": {
                "shijhon": __version__,
                "navidrome": nd.version if nd is not None else None,
                "navidrome_tested": status.PINNED_NAVIDROME,
                "database_schema": await status.schema(store),
                "database_schema_expected": status.bundled_schema(),
            },
            "started": at(self.started_at),
            "navidrome": navidrome_part,
            "catalog": catalog_part,
            "addons": listed,
            "albums_needing_a_look": look,
            "cleanup": cleanup_part,
            "restart": {
                "pending": bool(pending),
                # The settings' names as their pages show them: never their values.
                "settings": [str(item["label"]) for item in pending][:50],
            },
            "needs_attention": attention,
        }

    async def _replacing(self, fills: Any) -> list[dict[str, Any]]:
        """The edition changes left unfinished (a fill that failed, a stop), for the page:
        the album, why, and whether Shijhon tries again by itself."""
        assert self.store is not None
        found = []
        for left in await fills.replacements.all_unfinished():
            if self.jobs.running(left.album_id) is not None:
                continue  # (under way now: its own notice follows)
            row = await self.store.fetchone(
                "SELECT title, artist FROM album_matches WHERE album_id = ? AND scope = ?",
                [left.album_id, fills.scope],
            )
            artist = (row["artist"] if row else "") or "Unknown artist"
            title = (row["title"] if row else "") or "Unknown album"
            found.append(
                {
                    "name": f"{artist} \u2013 {title}",
                    "release": self.describer.label(left.new_ref) or left.new_ref,
                    "reason": left.reason,
                    "again": left.retry_at is not None,
                }
            )
        return found

    async def _change(
        self,
        fills: Any,
        cleanup: Any,
        job: library.Job,
        ref: str,
        label: str,
        *,
        expected: str | None = None,
    ) -> None:
        """One library write at a time (the second must see the first's result)."""

        def songs(count: int) -> str:
            return f"{count} song{'s' if count != 1 else ''}"

        try:
            async with self.jobs.one_write:
                take_out = cleanup.take_out_now if cleanup is not None else None
                decision = await fills.change_edition(
                    job.album_id, ref, take_out, expected=expected
                )
        except Changed:
            job.changed = True
            self.jobs.finish(
                job, ok=False, message=f"{job.title} was not changed: its match has changed."
            )
            return
        except InUse as exc:
            self.jobs.finish(
                job,
                ok=False,
                message=f"{job.title} stays as it is: songs added to it are in use"
                f" ({', '.join(exc.uses)}). Nothing was changed.",
            )
            return
        except ChoiceRefused as exc:
            self.jobs.finish(job, ok=False, message=f"{job.title} was not changed: {exc.reason}.")
            return
        except (CatalogError, NavidromeError, MaterializeError, NotFresh) as exc:
            reason = getattr(exc, "reason", None) or str(exc)
            self.jobs.finish(job, ok=False, message=f"{job.title} was not changed: {reason}.")
            return
        except BaseException as exc:
            message = f"{job.title} was not changed ({type(exc).__name__})."
            self.jobs.finish(job, ok=False, message=message)
            if not isinstance(exc, Exception):
                raise  # canceled (Shijhon stopping): the job is finished all the same
            log.exception("dashboard: changing the edition of %s failed", printable(job.title))
            return
        went = ""
        if decision.removed:
            went = f"The {songs(decision.removed)} added from its old edition"
            went += " was taken out. " if decision.removed == 1 else " were taken out. "
        if decision.outcome == "complete":
            message = f"{job.title}: {went}{label} adds nothing; the album is complete."
        else:
            message = (
                f"{job.title} is shown complete with {label} now. {went}Its missing songs"
                " are added when one of them is used."
            )
        self.jobs.finish(job, ok=True, message=message)

    async def _dont(
        self,
        fills: Any,
        cleanup: Any,
        job: library.Job,
        *,
        expected: str | None = None,
        writes: bool = False,
    ) -> None:
        """Leave the album with its own songs; the job says how it went. ``writes``: songs
        added to it may be taken out (one library write at a time)."""

        def songs(count: int) -> str:
            return f"{count} song{'s' if count != 1 else ''}"

        try:
            async with self.jobs.one_write if writes else contextlib.nullcontext():
                take_out = cleanup.take_out_now if cleanup is not None else None
                decision = await fills.dont_complete(job.album_id, take_out, expected=expected)
        except Changed:
            job.changed = True
            message = f"{job.title} was not changed: its match has changed."
            self.jobs.finish(job, ok=False, message=message)
            return
        except InUse as exc:
            self.jobs.finish(
                job,
                ok=False,
                message=f"{job.title} stays completed: songs added to it are in use"
                f" ({', '.join(exc.uses)}).",
            )
            return
        except ChoiceRefused as exc:
            self.jobs.finish(job, ok=False, message=f"{job.title} was not changed: {exc.reason}.")
            return
        except (CatalogError, NavidromeError, MaterializeError, NotFresh) as exc:
            reason = getattr(exc, "reason", None) or str(exc)
            self.jobs.finish(job, ok=False, message=f"{job.title} was not changed: {reason}.")
            return
        except BaseException as exc:
            message = f"{job.title} was not changed ({type(exc).__name__})."
            self.jobs.finish(job, ok=False, message=message)
            if not isinstance(exc, Exception):
                raise
            log.exception("dashboard: leaving %s with its own songs failed", printable(job.title))
            return
        message = f"{job.title} is left with its own songs."
        if decision.removed:
            one = decision.removed == 1
            message += (
                f" The {songs(decision.removed)} added to it {'was' if one else 'were'} taken out."
            )
        self.jobs.finish(job, ok=True, message=message + " Complete again undoes it.")

    async def _again(self, fills: Any, job: library.Job, *, expected: str | None = None) -> None:
        """Check the album again (``job.action``: check_again or complete_again) at the
        background check's pace, adding no files; the result is read from the album's own
        row (the match of a release shared by several owned albums may record it on another
        one). ``expected``: the match's state as the page showed it; a match changed since
        is left as it is."""
        services = self.services
        paced = services.library_pass.matcher if services and services.library_pass else None
        run = fills.complete_again if job.action == "complete_again" else fills.check_again
        try:
            decision = await run(job.album_id, matcher=paced, expected=expected)
        except Changed:
            job.changed = True
            message = f"{job.title} was not checked again: its match has changed."
            self.jobs.finish(job, ok=False, message=message)
            return
        except ChoiceRefused as exc:
            message = f"{job.title} was not checked again: {exc.reason}."
            self.jobs.finish(job, ok=False, message=message)
            return
        except BaseException as exc:
            self.jobs.finish(
                job,
                ok=False,
                message=f"{job.title} could not be checked again ({type(exc).__name__}).",
            )
            if not isinstance(exc, Exception):
                raise
            log.exception("dashboard: checking %s again failed", printable(job.title))
            return
        if decision is None:
            reason = "the catalog is resting" if fills.resting else "it could not be checked now"
            self.jobs.finish(job, ok=False, message=f"{job.title} was not checked again: {reason}.")
            return
        await self._again_result(fills, job)

    async def _again_result(self, fills: Any, job: library.Job) -> None:
        """Report the album's own saved result, including when a group match moved it."""
        assert self.store is not None
        row = await self.store.fetchone(
            "SELECT outcome, reason, picked FROM album_matches WHERE album_id = ? AND scope = ?",
            [job.album_id, fills.scope],
        )
        job.checked = True
        outcome, reason = (str(row["outcome"]), str(row["reason"] or "")) if row else ("", "")
        added = await self.store.fetchone(
            "SELECT 1 FROM releases WHERE owned_album_id = ?", [job.album_id]
        )
        ok = False
        if row is not None and outcome == "filled" and added is not None:
            words, ok = (
                f"{job.title} is listed as completed again: your files fit the songs added to it.",
                True,
            )
        elif row is not None and outcome in ("deferred", "filled"):
            picked = " Shijhon chose its edition among several that fit." if row["picked"] else ""
            words, ok = (
                f"{job.title} is completed now: it is shown complete, and its missing songs are"
                f" added when one of them is used.{picked}",
                True,
            )
        elif outcome == "complete":
            words, ok = f"{job.title} is complete as it is.", True
        elif outcome == "review" and reason == FILES_CHANGED:
            words = f"Original songs are still missing from {job.title}. No songs were changed."
        elif outcome == "review":
            words = f"{job.title} needs a look: {library.look_question(reason).lower()}."
        elif outcome == "none":
            headline, _ = library.not_done(outcome, reason)
            words = f"{job.title} is not completed: {headline.lower()}."
        elif outcome == "failed":
            words = (
                f"{job.title} could not be matched now ({reason}). Shijhon tries again by itself."
            )
        elif outcome == "kept":
            words = f"{job.title} stays as you chose: not completed."
        else:
            words = (
                f"{job.title} was not matched: it is completed already or no longer in the library."
            )
        self.jobs.finish(job, ok=ok, message=words)

    async def library_bulk(self, request: Request, session: Session) -> Response:
        """One action for the albums selected in a list - those ticked, or all the list
        holds under the search: started in the background, one album after another."""
        assert self.store is not None
        services = self.services
        fills = services.fills if services is not None else None
        form: dict[str, str] = request.state.form
        name = form.get("list", "")
        if fills is None:
            raise Refused(PlainTextResponse("Completing albums is off.\n", 409, headers=HEADERS))
        if name not in library.BULK:
            raise Refused(PlainTextResponse("No such list.\n", 400, headers=HEADERS))
        back = _library_back(form, _LIBRARY_PAGES[name], _LIBRARY_ANCHORS[name])

        def note(words: str, tone: str = "info") -> Response:
            self._remember(session, Flash("library", words=words, tone=tone))
            return self._see(back)

        action = form.get("action", "")
        if action not in library.BULK[name]:
            return note("Choose one of the actions for the selected albums.", "error")
        # What the page showed, by the token its form carries: never the list as it is now.
        selection = self.jobs.selections.find(session.token_hash, name, form.get("selection", ""))
        if selection == library.USED:
            return note(
                "That selection was used already: its action was started before, and nothing"
                " was started again. Select the albums anew.",
            )
        if isinstance(selection, str):
            return note(
                "The page was loaded too long ago to act on its lists. It is loaded anew:"
                " select the albums again.",
                "error",
            )
        listed = list(selection.albums)
        if form.get("all") != "1":  # those ticked, in the list's order
            ticked = {key[len("album:") :] for key in form if key.startswith("album:")}
            listed = [album_id for album_id in listed if album_id in ticked]
        if not listed:
            return note("Select the albums first.", "error")
        if action in ("check_again", "complete_again") and fills.resting:
            until = when(_wall(fills.resting_until, fills.clock))
            return note(
                "Nothing is checked again now: the catalog is resting after errors. Try again"
                f" after {until}.",
                "error",
            )
        batch = self.jobs.begin(action, selection, listed)
        if batch is None:
            return note("Another action for several albums is running; wait for it or stop it.")
        who = printable(session.username)
        log.info("dashboard: %s started %s for %d album(s)", who, action, len(listed))
        if not self.host.try_spawn(lambda: self._bulk(fills, batch)):
            batch.stopped, batch.finished = "Shijhon is stopping", self.jobs.clock()
            return note("Shijhon is stopping; nothing done.", "error")
        return self._see(back)

    async def library_bulk_stop(self, request: Request, session: Session) -> Response:
        """Stop the action for several albums after the album under way."""
        form: dict[str, str] = request.state.form
        batch = self.jobs.batch
        if batch is not None and batch.finished is None:
            batch.stopping = True
            log.info("dashboard: %s stopped the action for several albums",
                     printable(session.username))  # fmt: skip
        return self._see(_library_back(form, "look", "albums"))

    async def _bulk(self, fills: Any, batch: library.Batch) -> None:
        """The batch's albums, one after another - each through the action it would get
        alone, with its own checks under its own locks, and only while its match is still
        as the page showed it."""
        try:
            for album_id in batch.albums:
                if batch.stopping:
                    batch.stopped = "you stopped it"
                    break
                if batch.action in ("check_again", "complete_again") and fills.resting:
                    batch.stopped = "the catalog is resting after errors"
                    break
                await self._bulk_one(fills, batch, album_id)
        except Exception as exc:
            batch.stopped = f"an unexpected error ({type(exc).__name__})"
            log.exception("dashboard: the action for several albums failed")
        except BaseException:  # canceled (Shijhon stopping): it ends here all the same
            batch.stopped = "Shijhon is stopping"
            raise
        finally:
            batch.current = ""
            batch.finished = self.jobs.clock()
            log.info("dashboard: %s", batch.summary())

    async def _bulk_one(self, fills: Any, batch: library.Batch, album_id: str) -> None:
        assert self.store is not None
        services = self.services
        cleanup = services.cleanup if services is not None else None
        action, shown = batch.action, batch.shown[album_id]
        if shown.outcome not in library.ACTIONS[action]:
            batch.note("unfit")  # (another kind of row of the list: not this action's)
            return
        found = await self.store.fetchone(
            "SELECT title, artist FROM album_matches WHERE album_id = ? AND scope = ?",
            [album_id, fills.scope],
        )
        if found is None:  # (no match at all any more)
            batch.note("changed")
            return
        title = found["title"] or f"Unknown album ({album_id})"
        title = f"{found['artist'] or 'Unknown artist'} \u2013 {title}"
        if shown.outcome == "filled" and (cleanup is None or cleanup.usage is None):
            batch.note("failed", f"{title}: {NO_USAGE}.")
            return
        batch.current = title
        job = self.jobs.claim(album_id, title, action)
        if job is None:
            batch.note("failed", f"{title} is busy with another action.")
            return
        # Each action checks, under its own locks, that the match is still as shown.
        try:
            if action == "dont_complete":
                writes = shown.outcome == "filled"
                await self._dont(fills, cleanup, job, expected=shown.state, writes=writes)
            else:
                await self._again(fills, job, expected=shown.state)
        finally:
            self.jobs.drop(job)  # the batch says how it went: no notice of its own
        if job.changed:
            batch.note("changed")
        elif job.ok:
            batch.note("ok")
        elif job.checked:
            batch.note("same")  # checked again, and not completed
        else:
            batch.note("failed", job.message or f"{title}: nothing done.")

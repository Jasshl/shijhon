"""Whether apps can use the library through Shijhon, and what else works: one check in the
service, shared by ``/health`` (and so ``shijhon check``, the Compose health check and
setup.sh's last step) and the Diagnostics page. Its states and their words are
``health.py``'s.

Apps can use the library when Shijhon's service account signs in to Navidrome, the
configured library is there and its index can be read (the required results). Beside them:
whether Navidrome is a version Shijhon works with (from the same answer), whether catalog
albums can be added (the library write gate, ``PlaceholderWrites``) and the library's album
grouping pauses that, and the optional capabilities, a catalog and add-ons' audio.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

import anyio

from shijhon.collection.reader import SERVICE_ADMIN, SERVICE_LIBRARY, SERVICE_SIGN_IN
from shijhon.health import Report, Result
from shijhon.navidrome.album_rule import AlbumGrouping, GroupingDecision
from shijhon.navidrome.checks import TESTED_VERSION, PlaceholderWrites, WriteDecision, version_state
from shijhon.navidrome.client import NavidromeError, NavidromeService

DEADLINE = 5.0  # seconds the whole check may take (Compose's probe waits 8 s, the CLI 10)
NAVIDROME_LIMIT = 3.0  # ... of which a look at Navidrome
INDEX_LIMIT = 1.0  # ... and a look at Shijhon's own library index
KEEP_SECONDS = 10.0  # a result is reused this long (``/health`` may be asked often)
# ... and this long while Navidrome refuses the service account: each look is a failed
# sign-in in Navidrome's log.
REFUSED_SECONDS = 60.0

log = logging.getLogger(__name__)

# The optional capabilities' results (a catalog, add-ons' audio), from what Shijhon knows
# already: nothing is asked of the catalog or the add-ons for them.
Optional = Callable[[], Awaitable[tuple[Result, ...]]]


class _Job:
    """One piece of the check's work, run apart so that a waiter can stop waiting while it
    goes on (a stalled SQLite read cannot be cut off): its outcome, once done."""

    def __init__(self) -> None:
        self.done = anyio.Event()
        self.value: Any = None
        self.failed = ""  # why it did not finish ("": it did, or it runs)


class _Look:
    """The look under way: every caller that waits for it gets its one outcome."""

    def __init__(self) -> None:
        self.done = anyio.Event()
        self.report: Report | None = None


class Readiness:
    """The check, run in the service, bounded by ``DEADLINE`` - well inside the shortest
    probe's patience (Compose's health check gives it 8 s).

    The required results are looked at within it: Navidrome's answer (``NAVIDROME_LIMIT``)
    and Shijhon's own index (``INDEX_LIMIT``). The index lookup runs apart: a waiter stops
    at the limit even while a stalled read goes on ("not readable", not ready), and a later
    look waits for that same read rather than start another. The others - the write gate's
    decision and the optional capabilities, each on its own - never delay or fail that
    answer: they are worked out beside it, waited for only while the deadline allows, and
    otherwise given as last known, or "unchecked" when nothing is known yet. The write gate
    a library write asks stays its own (``PlaceholderWrites.refused(fresh=True)``).

    A result is reused for ``KEEP_SECONDS``. Callers at once - also Diagnostics' fresh
    checks - share one look and get its one outcome; a look that fails is an "unchecked"
    report (``Report.unknown``) for all of them, never an expired one."""

    def __init__(
        self,
        navidrome: NavidromeService,
        writes: PlaceholderWrites,
        *,
        prepared: Callable[[], Awaitable[bool]],
        grouping: AlbumGrouping | None = None,
        problem: Callable[[], str] = lambda: "",
        settled: Callable[[], bool] = lambda: True,
        optional: Optional | None = None,
        spawn: Callable[[Callable[[], Coroutine[Any, Any, None]]], bool] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """``prepared``: whether the library has a complete index that reads can use (its
        snapshot, and that snapshot's facts in the query index). ``problem``: why the
        service account cannot prepare it ("": nothing known; ``SourceRefresh``).
        ``settled``: whether the proxy passes requests on (``Forwarding.is_settled``).
        ``spawn``: starts background work (False: not started); without it, the work runs
        in the check itself, cut off at its limit where it awaits."""
        self.navidrome = navidrome
        self.writes = writes
        self.grouping = grouping
        self.prepared = prepared
        self.problem = problem
        self.settled = settled
        self.optional = optional
        self.spawn = spawn
        self.clock = clock
        self._report: Report | None = None
        self._until = 0.0
        self._looking: _Look | None = None
        self._others: dict[str, Result] = {}  # the other results, as last worked out
        self._jobs: dict[str, _Job] = {}  # work under way, by name: one each
        self._told: object = None  # Navidrome's version, as this look's answer gave it

    async def check(self, *, fresh: bool = False) -> Report:
        """The report; ``fresh``: looked at now (Diagnostics), the write gate too - or the
        look under way, shared. Never raises (a cancellation of the caller aside)."""
        look = self._looking
        if look is not None:  # (a look under way first: newer than what is kept)
            await look.done.wait()
            assert look.report is not None
            return look.report
        if not fresh and self._report is not None and self.clock() < self._until:
            return self._report
        look = self._looking = _Look()
        try:
            report = await self._look(fresh)
        except Exception as exc:  # (one outcome for every caller: unchecked, not cached)
            log.warning("readiness: the check failed: %s", type(exc).__name__)
            report = Report.unknown(optional=self.optional is not None)
            self._report = None  # (and what was kept is no longer served: asked again)
        except BaseException:  # canceled: those waiting get "unchecked", not an old one
            look.report = Report.unknown(optional=self.optional is not None)
            self._report = None
            raise
        else:
            navidrome = report.get("navidrome")
            keep = REFUSED_SECONDS if navidrome and navidrome.state == "refused" else KEEP_SECONDS
            self._report, self._until = report, self.clock() + keep
        finally:
            self._looking = None
            if look.report is None:
                look.report = report
            look.done.set()
        return report

    async def _job(
        self,
        name: str,
        work: Callable[[], Awaitable[Any]],
        seconds: float,
        done: Callable[[_Job], None] = lambda job: None,
    ) -> _Job:
        """``work`` run apart (one at a time by ``name``), waited for at most ``seconds``:
        the job, done or still running. ``done``: called when it ends, waited for or not."""
        job = self._jobs.get(name)
        if job is None:
            job = self._jobs[name] = _Job()
            started = job

            async def run() -> None:
                try:
                    started.value = await work()
                except Exception as exc:
                    started.failed = type(exc).__name__
                except BaseException:  # (canceled: cut off at its limit, or shutting down)
                    started.failed = "canceled"
                    raise
                finally:
                    if self._jobs.get(name) is started:
                        del self._jobs[name]
                    done(started)
                    started.done.set()

            if self.spawn is None or not self.spawn(run):
                with anyio.move_on_after(max(0.0, seconds)) as waited:
                    await run()
                if waited.cancelled_caught:  # (cut off where it awaited)
                    job.failed = job.failed or "timeout"
                return job
        with anyio.move_on_after(max(0.0, seconds)):
            await job.done.wait()
        return job

    async def _look(self, fresh: bool) -> Report:
        deadline = self.clock() + DEADLINE
        self._told = None
        navidrome, library = await self._library()
        answering = navidrome == "answering"

        def keep_writes(job: _Job) -> None:
            if job.failed:
                log.debug("readiness: the write gate's decision failed: %s", job.failed)
                self._others.pop("writes", None)
            else:
                self._others["writes"] = self._writes(job.value)

        def keep_grouping(job: _Job) -> None:
            if job.failed:
                log.debug("readiness: the album grouping's decision failed: %s", job.failed)
                self._others.pop("grouping", None)
            else:
                self._others["grouping"] = self._grouping(job.value)

        def keep_optional(job: _Job) -> None:
            if job.failed:
                log.debug("readiness: the optional results failed: %s", job.failed)
                self._others.pop("catalog", None)
                self._others.pop("audio", None)
            else:
                for result in job.value:
                    self._others[result.key] = result

        async with anyio.create_task_group() as group:  # (the two groups apart)
            if answering:
                group.start_soon(
                    self._job,
                    "writes",
                    lambda: self.writes.decide(fresh=fresh),
                    deadline - self.clock(),
                    keep_writes,
                )
            if answering and self.grouping is not None:
                grouping = self.grouping
                group.start_soon(
                    self._job,
                    "grouping",
                    lambda: grouping.decide(fresh=fresh),
                    deadline - self.clock(),
                    keep_grouping,
                )
            if self.optional is not None:
                group.start_soon(
                    self._job, "optional", self.optional, deadline - self.clock(), keep_optional
                )
        results = [Result("navidrome", navidrome), Result("library", library)]
        if self._told is None:  # (Navidrome did not answer)
            results.append(Result("version", "unreachable"))
        else:
            told = str(self._told).split(" ")[0]
            detail = f"Navidrome {told}, Shijhon is tested with {TESTED_VERSION}." if told else ""
            results.append(Result("version", version_state(self._told), detail))
        writes = self._others.get("writes", Result("writes", "unchecked"))
        if not answering:  # (no sign-in tried for it: one more failure in Navidrome's log)
            writes = Result("writes", "unreachable")
        results.append(writes)
        if self.grouping is not None:
            grouping_result = self._others.get("grouping", Result("grouping", "unchecked"))
            if not answering:
                grouping_result = Result("grouping", "unreachable")
            results.append(grouping_result)
        if self.optional is not None:
            results += [
                self._others.get(key, Result(key, "unchecked")) for key in ("catalog", "audio")
            ]
        return Report(tuple(results))

    @staticmethod
    def _writes(decision: WriteDecision) -> Result:
        """The gate's decision as a result: whether it is from Navidrome's configuration or
        as the administrator declares it is part of the state (``/health`` carries it),
        the value found only of the detail (Diagnostics)."""
        state = decision.state
        if decision.declared and state in ("allowed", "purges"):
            state += " as declared"
        detail = f'Scanner.PurgeMissing is "{decision.value}".' if decision.value else ""
        return Result("writes", state, detail)

    @staticmethod
    def _grouping(decision: GroupingDecision) -> Result:
        """The album grouping's decision as a result; the rules only in the detail, and the
        rule in effect as its value (the one "Keep the new grouping" keeps)."""
        rule = decision.rule.spec if decision.rule is not None else ""
        if decision.state == "changed":
            detail = f'Noted "{decision.recorded}", now "{rule}".'
        else:
            detail = f'"{rule}"' if rule else ""
        return Result("grouping", decision.state, detail, rule)

    async def _library(self) -> tuple[str, str]:
        """The states of Navidrome and of the library."""
        try:
            with anyio.fail_after(NAVIDROME_LIMIT):
                answer = await self.navidrome.subsonic("getMusicFolders")
        except NavidromeError as exc:
            if exc.code in (40, 41) or exc.status in (401, 403):
                return "refused", "unknown"
            return "not answering", "unknown"
        except (TimeoutError, OSError):
            return "not answering", "unknown"
        self._told = answer.get("serverVersion", "") if isinstance(answer, dict) else ""
        if not self.settled():
            return "starting", "unknown"
        problem = self.problem()
        if problem == SERVICE_SIGN_IN:
            return "refused", "unknown"
        if problem == SERVICE_ADMIN:
            return "not admin", "unknown"
        try:
            folders = answer["musicFolders"].get("musicFolder", [])
            ids = {int(folder["id"]) for folder in folders if "id" in folder}
        except (KeyError, TypeError, ValueError, AttributeError):
            ids = set()
        if problem == SERVICE_LIBRARY:  # (an explicit denial: before what is not visible)
            return "answering", "no access"
        if self.navidrome.library_id not in ids:
            return "answering", "not visible"
        # Its own database, read apart: a stalled read is "not readable" at the limit. A
        # read an earlier look began is not waited for, nor used once it ends (it may say
        # what is no longer so): not readable until a read of this look's own answers;
        # its end frees the slot for that.
        if "index" in self._jobs:
            return "answering", "not readable"
        job = await self._job("index", self.prepared, INDEX_LIMIT)
        if not job.done.is_set() or job.failed:
            log.warning("readiness: Shijhon's library index could not be read: %s",
                        job.failed or "no answer within the limit")  # fmt: skip
            return "answering", "not readable"
        return "answering", "ready" if job.value else "preparing"

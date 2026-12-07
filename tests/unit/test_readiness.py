"""The readiness check (``readiness.py``) and the write gate's decision it reports: each
state from what Navidrome answers, a result reused for a while and shared by callers at
once, ``/health``'s coarse answer and the words ``shijhon check`` makes of it."""

from __future__ import annotations

from typing import Any

import anyio
import pytest

from shijhon.collection.reader import SERVICE_ADMIN, SERVICE_LIBRARY, SERVICE_SIGN_IN
from shijhon.health import STATES, Report, Result
from shijhon.navidrome.checks import PlaceholderWrites
from shijhon.navidrome.client import NavidromeError, ServiceRefused
from shijhon.readiness import KEEP_SECONDS, REFUSED_SECONDS, Readiness

pytestmark = pytest.mark.anyio


class Navidrome:
    """Navidrome as the check and the gate ask it: its libraries and its configuration."""

    def __init__(self) -> None:
        self.library_id = 1
        self.folders: list[int] | None = [1, 2]  # None: no answer
        self.code: int | None = None  # a Subsonic error code
        self.config: Any = {"config": {"Scanner": {"PurgeMissing": "never"}}}
        self.asked = 0
        self.native_asked = 0
        self.delay = 0.0
        self.version = "0.65.0 (test)"

    async def subsonic(self, method: str, params: Any = ()) -> dict[str, Any]:
        assert method == "getMusicFolders"
        self.asked += 1
        await anyio.sleep(self.delay)
        if self.code is not None:
            raise NavidromeError("getMusicFolders: refused", self.code)
        if self.folders is None:
            raise NavidromeError("getMusicFolders: ConnectError")
        folders = {"musicFolder": [{"id": i, "name": "x"} for i in self.folders]}
        return {"serverVersion": self.version, "musicFolders": folders}

    async def native_json(self, method: str, path: str) -> Any:
        self.native_asked += 1
        if isinstance(self.config, Exception):
            raise self.config
        return self.config


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def readiness(
    navidrome: Navidrome,
    *,
    prepared: bool = True,
    problem: str = "",
    stated: str = "",
    clock: Clock | None = None,
    optional: Any = None,
) -> Readiness:
    writes = PlaceholderWrites(navidrome, stated=stated)  # type: ignore[arg-type]
    state = {"prepared": prepared, "problem": problem}

    async def is_prepared() -> bool:
        return state["prepared"]

    found = Readiness(
        navidrome,  # type: ignore[arg-type]
        writes,
        prepared=is_prepared,
        problem=lambda: state["problem"],
        optional=optional,
        clock=clock or Clock(),
    )
    found.state = state  # type: ignore[attr-defined]
    return found


def states(report: Report) -> dict[str, str]:
    return {result.key: result.state for result in report.results}


async def test_a_ready_library() -> None:
    report = await readiness(Navidrome()).check()
    assert states(report) == {
        "navidrome": "answering",
        "library": "ready",
        "version": "tested",
        "writes": "allowed",
    }
    assert report.ready
    assert report.health() == {
        "status": "ready",
        "serving": True,
        "navidrome": "answering",
        "library": "ready",
        "version": "tested",
        "writes": "allowed",
    }


@pytest.mark.parametrize(
    ("told", "state"),
    [
        ("0.64.2 (abc123)", "older"),
        ("0.65.0-SNAPSHOT", "tested"),
        ("0.65.1 (abc123)", "newer"),
        ("1.0.0", "newer"),
        ("", "not told"),
    ],
)
async def test_an_older_navidrome_is_not_ready(told: str, state: str) -> None:
    """An older Navidrome has no ``tokenInfo``, so the sign-in check fails: "not ready" on
    ``/health`` (deploy gates catch it), while apps still reach the library through it."""
    nd = Navidrome()
    nd.version = told
    report = await readiness(nd).check()
    version = report.get("version")
    assert version is not None and version.state == state
    assert version.ok == (state != "older")
    assert report.usable
    assert report.ready == (state != "older")
    assert report.health()["status"] == ("not ready" if state == "older" else "ready")
    nd.folders = None
    unreachable = await readiness(nd).check()
    assert states(unreachable)["version"] == "unreachable"


@pytest.mark.parametrize(
    ("change", "navidrome", "library"),
    [
        ({"folders": None}, "not answering", "unknown"),
        ({"code": 40}, "refused", "unknown"),
        ({"code": 41}, "refused", "unknown"),
        ({"folders": [2]}, "answering", "not visible"),
    ],
)
async def test_what_navidrome_answers(change: dict[str, Any], navidrome: str, library: str) -> None:
    nd = Navidrome()
    for key, value in change.items():
        setattr(nd, key, value)
    report = await readiness(nd).check()
    assert states(report)["navidrome"] == navidrome
    assert states(report)["library"] == library
    assert not report.ready
    if navidrome != "answering":
        # No sign-in is tried for the write gate: one more failure in Navidrome's log.
        assert states(report)["writes"] == "unreachable" and nd.native_asked == 0


@pytest.mark.parametrize(
    ("problem", "navidrome", "library"),
    [
        (SERVICE_SIGN_IN, "refused", "unknown"),
        (SERVICE_ADMIN, "not admin", "unknown"),
        (SERVICE_LIBRARY, "answering", "no access"),
    ],
)
async def test_what_the_library_preparation_found(
    problem: str, navidrome: str, library: str
) -> None:
    report = await readiness(Navidrome(), problem=problem).check()
    assert (states(report)["navidrome"], states(report)["library"]) == (navidrome, library)
    assert not report.ready


async def test_a_library_without_its_first_index_is_preparing() -> None:
    report = await readiness(Navidrome(), prepared=False).check()
    assert states(report)["library"] == "preparing" and not report.ready
    assert report.health()["status"] == "not ready"


@pytest.mark.parametrize(
    ("config", "stated", "state", "declared"),
    [
        ({"config": {"Scanner": {"PurgeMissing": "always"}}}, "", "purges", False),
        (NavidromeError("config: not shown", status=404), "", "unknown", False),
        (NavidromeError("config: not shown", status=404), "never", "allowed", True),
        (NavidromeError("config: not shown", status=404), "full", "purges", True),
        (NavidromeError("config/: ConnectError"), "never", "unreachable", False),
        (ServiceRefused("service login failed (401)", status=401), "", "unreachable", False),
    ],
)
async def test_the_write_gate_decides_catalog_additions(
    config: Any, stated: str, state: str, declared: bool
) -> None:
    """The library write gate's own decision (``PlaceholderWrites``), the administrator's
    declared value among its sources and said as such (also in ``/health``); writes never
    decide whether apps can use the library."""
    nd = Navidrome()
    nd.config = config
    check = readiness(nd, stated=stated)
    report = await check.check()
    writes = report.get("writes")
    shown = state + (" as declared" if declared else "")
    assert writes is not None and writes.state == shown
    assert report.health()["writes"] == shown
    assert report.ready
    decision = check.writes.decision
    assert decision.state == state and decision.declared == declared
    assert (decision.refused is None) == (state == "allowed")
    assert bool(writes.detail) == bool(decision.value)


async def test_a_result_is_reused_and_shared() -> None:
    nd, clock = Navidrome(), Clock()
    check = readiness(nd, clock=clock)
    nd.delay = 0.05
    async with anyio.create_task_group() as group:
        for _ in range(5):
            group.start_soon(check.check)
    assert nd.asked == 1  # (callers at once wait for the one look)
    await check.check()
    assert nd.asked == 1
    clock.now += KEEP_SECONDS + 1
    await check.check()
    assert nd.asked == 2
    await check.check(fresh=True)  # (Diagnostics: now)
    assert nd.asked == 3


async def test_a_refused_service_account_is_asked_less_often() -> None:
    nd, clock = Navidrome(), Clock()
    nd.code = 40
    check = readiness(nd, clock=clock)
    await check.check()
    clock.now += KEEP_SECONDS + 1
    await check.check()
    assert nd.asked == 1
    clock.now += REFUSED_SECONDS
    await check.check()
    assert nd.asked == 2


async def test_the_optional_capabilities_do_not_decide_readiness() -> None:
    async def optional() -> tuple[Result, ...]:
        return Result("catalog", "failing"), Result("audio", "none")

    report = await readiness(Navidrome(), optional=optional).check()
    assert report.ready
    assert report.health()["catalog"] == "failing" and report.health()["audio"] == "none"


def test_every_state_has_words_and_a_plain_reason() -> None:
    for key, known in STATES.items():
        for state, words in known.items():
            assert words.words and words.reason.endswith("."), (key, state)
            assert words.level in ("ok", "off", "wait", "problem"), (key, state)
            assert not words.step or words.step.endswith("."), (key, state)


def test_check_says_what_the_server_says_from_the_states_alone() -> None:
    """``shijhon check`` reads only ``/health``: the same words and steps from the states,
    the server's details (Diagnostics only) left out; another version's state is said as it
    came, and keys it does not know are left out."""
    server = Report(
        (
            Result("navidrome", "answering"),
            Result("library", "preparing"),
            Result("writes", "allowed", "a detail"),
        )
    )
    health = {**server.health(), "something new": "x"}
    read = Report.from_health(health)
    assert [r.state for r in read.results] == ["answering", "preparing", "allowed"]
    lines = read.lines()
    assert lines[0] == "Not ready: apps cannot use the library yet."
    assert any("Library" in line and "Preparing." in line for line in lines)
    assert any(line.strip() == f"Next: {STATES['library']['preparing'].step}" for line in lines)
    assert not any("a detail" in line for line in lines)
    odd = Report.from_health({"navidrome": "answering", "library": "frozen"})
    library = odd.get("library")
    assert library is not None and not library.ok and library.known.words == "Frozen"
    assert not odd.ready


async def test_not_ready_while_the_proxy_passes_nothing_on() -> None:
    """The proxy's startup gate (``Forwarding.is_settled``): Navidrome answers, but requests
    are not forwarded yet."""
    nd = Navidrome()
    writes = PlaceholderWrites(nd)  # type: ignore[arg-type]
    settled = {"yes": False}

    async def prepared() -> bool:
        return True

    check = Readiness(nd, writes, prepared=prepared, settled=lambda: settled["yes"])  # type: ignore[arg-type]
    report = await check.check()
    assert states(report)["navidrome"] == "starting" and not report.ready
    settled["yes"] = True
    assert (await check.check(fresh=True)).ready


async def test_a_slow_write_gate_never_delays_the_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review blocking 2: only Navidrome's configuration is slow. Callers at once get the
    required answer within the deadline, the write gate as not known yet; the lookup goes
    on in the background and is used once it is done."""
    from shijhon import readiness as module

    monkeypatch.setattr(module, "DEADLINE", 0.5)
    nd = Navidrome()
    release = anyio.Event()

    async def slow_config(method: str, path: str) -> Any:
        nd.native_asked += 1
        await release.wait()
        return {"config": {"Scanner": {"PurgeMissing": "never"}}}

    nd.native_json = slow_config  # type: ignore[method-assign]
    async with anyio.create_task_group() as group:

        def spawn(work: Any) -> bool:
            group.start_soon(work)
            return True

        check = readiness(nd)
        check.spawn = spawn
        reports: list[Report] = []
        started = anyio.current_time()

        async def ask() -> None:
            reports.append(await check.check())

        async with anyio.create_task_group() as callers:
            for _ in range(5):
                callers.start_soon(ask)
        assert anyio.current_time() - started < 1.0
        assert nd.asked == 1 and nd.native_asked == 1
        for report in reports:
            assert report.ready and states(report)["writes"] == "unchecked"
        release.set()
        await anyio.sleep(0.05)
        report = await check.check(fresh=True)
        assert states(report)["writes"] == "allowed"


async def test_failing_optional_work_is_unknown_and_ready_stays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken() -> tuple[Result, ...]:
        raise RuntimeError("stored sources unreadable")

    async def decide(*, fresh: bool = False) -> Any:
        raise RuntimeError("the gate broke")

    check = readiness(Navidrome(), optional=broken)
    check.writes.decide = decide  # type: ignore[method-assign]
    report = await check.check()
    assert report.ready
    assert states(report) == {
        "navidrome": "answering",
        "library": "ready",
        "version": "tested",
        "writes": "unchecked",
        "catalog": "unchecked",
        "audio": "unchecked",
    }


async def test_an_unreadable_index_is_a_bounded_not_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    from shijhon import readiness as module

    monkeypatch.setattr(module, "INDEX_LIMIT", 0.2)
    check = readiness(Navidrome())

    async def stuck() -> bool:
        await anyio.sleep(10)
        return True

    async def broken() -> bool:
        raise OSError("disk I/O error")

    for prepared in (stuck, broken):
        check.prepared = prepared
        started = anyio.current_time()
        report = await check.check(fresh=True)
        assert anyio.current_time() - started < 1.0
        assert states(report)["library"] == "not readable" and not report.ready


async def test_health_answers_with_the_status_of_the_check() -> None:
    """``/health``'s HTTP status follows the report; a stray failure is a 503 answer."""
    import json
    from types import SimpleNamespace

    from shijhon.app import ShijhonApp

    async def answer(readiness: Any, method: str = "GET") -> tuple[int, Any]:
        sent: list[dict[str, Any]] = []

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        await ShijhonApp._health(SimpleNamespace(readiness=readiness), {"method": method}, send)  # type: ignore[arg-type]
        body = sent[1]["body"]
        return sent[0]["status"], json.loads(body) if body else None

    ready = readiness(Navidrome())
    assert (await answer(ready))[0] == 200
    preparing = readiness(Navidrome(), prepared=False)
    status, body = await answer(preparing)
    assert status == 503 and body["status"] == "not ready" and body["library"] == "preparing"

    class Broken:
        async def check(self) -> Report:
            raise RuntimeError("no")

    status, body = await answer(Broken())  # (still Shijhon's recognized "not ready")
    assert status == 503 and body["status"] == "not ready" and body["library"] == "unchecked"
    assert (await answer(None))[1]["status"] == "starting"
    assert (await answer(ready, "HEAD")) == (200, None)
    assert (await answer(ready, "POST"))[0] == 405


async def test_a_stalled_index_read_is_cut_off_and_not_started_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Delta review blocking 2: a synchronous SQLite read that stalls (in a worker thread,
    which cannot be canceled) is "not readable" at the limit for every caller, and later
    looks wait for that same read instead of starting another."""
    import threading

    from shijhon import readiness as module

    monkeypatch.setattr(module, "INDEX_LIMIT", 0.05)
    monkeypatch.setattr(module, "DEADLINE", 0.1)
    release = threading.Event()
    reads = {"started": 0}

    def stalled_read() -> bool:
        reads["started"] += 1
        release.wait(5)
        return True

    async def prepared() -> bool:
        return await anyio.to_thread.run_sync(stalled_read)

    async with anyio.create_task_group() as group:

        def spawn(work: Any) -> bool:
            group.start_soon(work)
            return True

        check = readiness(Navidrome())
        check.prepared, check.spawn = prepared, spawn
        reports: list[Report] = []

        async def ask() -> None:
            reports.append(await check.check(fresh=True))

        started = anyio.current_time()
        async with anyio.create_task_group() as callers:
            for _ in range(3):
                callers.start_soon(ask)
        assert anyio.current_time() - started < 0.4
        assert {states(r)["library"] for r in reports} == {"not readable"}
        assert not any(r.ready for r in reports)
        await check.check(fresh=True)  # a later look: the same read, not another
        assert reads["started"] == 1
        release.set()
        await anyio.sleep(0.1)
        assert (await check.check(fresh=True)).ready
        assert reads["started"] == 2


@pytest.mark.parametrize("before", [True, False])
async def test_a_failed_look_gives_every_caller_the_same_recognized_answer(
    monkeypatch: pytest.MonkeyPatch, before: bool
) -> None:
    """Delta review blocking 3: an expired ready report (or none), three callers, and the
    new look fails: all three get the same "not ready" answer, which ``shijhon check``
    recognizes as Shijhon's - never the expired one."""
    from shijhon.health import read_answer

    clock = Clock()
    check = readiness(Navidrome(), clock=clock)
    if before:
        assert (await check.check()).ready
        clock.now += KEEP_SECONDS + 1  # (expired)
    gate = anyio.Event()

    async def failing(fresh: bool) -> Report:
        await gate.wait()
        raise RuntimeError("the look broke")

    check._look = failing  # type: ignore[method-assign]
    reports: list[Report] = []

    async def ask() -> None:
        reports.append(await check.check())

    async with anyio.create_task_group() as callers:
        for _ in range(3):
            callers.start_soon(ask)
        await anyio.sleep(0.05)
        gate.set()
    assert len({id(r) for r in reports}) == 1 and not reports[0].ready
    assert read_answer(503, reports[0].health()).kind == "not ready"


async def test_a_canceled_look_gives_those_waiting_no_expired_answer() -> None:
    clock = Clock()
    check = readiness(Navidrome(), clock=clock)
    assert (await check.check()).ready
    clock.now += KEEP_SECONDS + 1
    gate = anyio.Event()

    async def slow(fresh: bool) -> Report:
        await gate.wait()
        raise AssertionError("not reached")

    check._look = slow  # type: ignore[method-assign]
    waiting: list[Report] = []
    async with anyio.create_task_group() as group:
        leader = anyio.CancelScope()

        async def lead() -> None:
            with leader:
                await check.check()

        async def follow() -> None:
            waiting.append(await check.check())

        group.start_soon(lead)
        await anyio.sleep(0.02)
        group.start_soon(follow)
        await anyio.sleep(0.02)
        leader.cancel()
    assert len(waiting) == 1 and not waiting[0].ready
    assert states(waiting[0])["library"] == "unchecked"


@pytest.mark.parametrize(("then", "now"), [(True, False), (False, True)])
async def test_a_late_index_read_never_decides_a_later_look(
    monkeypatch: pytest.MonkeyPatch, then: bool, now: bool
) -> None:
    """Second delta review should-fix 2: a read that stalled after it saw the index (usable
    or not) ends while a later look waits; that look does not use it, and the next one
    reads again and says what is so now."""
    import threading

    from shijhon import readiness as module

    monkeypatch.setattr(module, "INDEX_LIMIT", 0.05)
    monkeypatch.setattr(module, "DEADLINE", 0.2)
    release = threading.Event()
    seen = {"usable": then, "stall": True}

    def read() -> bool:
        found = seen["usable"]
        if seen["stall"]:
            release.wait(5)
        return found

    async def prepared() -> bool:
        return await anyio.to_thread.run_sync(read)

    async with anyio.create_task_group() as group:

        def spawn(work: Any) -> bool:
            group.start_soon(work)
            return True

        check = readiness(Navidrome())
        check.prepared, check.spawn = prepared, spawn
        assert states(await check.check(fresh=True))["library"] == "not readable"
        seen["usable"], seen["stall"] = now, False
        group.start_soon(lambda: anyio.to_thread.run_sync(release.set))
        later = await check.check(fresh=True)  # (the old read ends meanwhile)
        assert states(later)["library"] == "not readable" and not later.ready
        await anyio.sleep(0.05)
        current = await check.check(fresh=True)
        assert states(current)["library"] == ("ready" if now else "preparing")


async def test_a_failed_forced_look_drops_the_kept_answer() -> None:
    """Second delta review should-fix 3: a still-valid ready answer, a Diagnostics check
    that fails, and a public check at once: both get the failed look's answer, and the next
    public check looks again instead of serving the old ready."""
    check = readiness(Navidrome())
    assert (await check.check()).ready  # kept for KEEP_SECONDS
    gate = anyio.Event()
    looks = {"n": 0}
    real = check._look

    async def failing(fresh: bool) -> Report:
        looks["n"] += 1
        if looks["n"] == 1:
            await gate.wait()
            raise RuntimeError("the forced look broke")
        return await real(fresh)

    check._look = failing  # type: ignore[method-assign]
    found: dict[str, Report] = {}

    async def diagnostics() -> None:
        found["forced"] = await check.check(fresh=True)

    async def public() -> None:
        found["public"] = await check.check()

    async with anyio.create_task_group() as group:
        group.start_soon(diagnostics)
        await anyio.sleep(0.02)
        group.start_soon(public)
        await anyio.sleep(0.02)
        gate.set()
    assert found["forced"] is found["public"] and not found["public"].ready
    again = await check.check()
    assert looks["n"] == 2 and again.ready

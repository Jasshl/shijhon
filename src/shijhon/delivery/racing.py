"""A play's plan: its add-ons in steps, raced within each step's time with their
availability checks (``ready_checks``), and fetches ahead asking one add-on at a time.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

import anyio

from shijhon.delivery import pacing
from shijhon.delivery.addon import NEEDS_SIGN_IN, AddonError, Availability
from shijhon.delivery.answering import Answering, _closed
from shijhon.delivery.plays import (
    _ACCEPT,
    _RACING,
    CUT_SECONDS,
    Opened,
    Pin,
    Track,
    _either,
    known_of,
    log,
)
from shijhon.delivery.ranges import ByteRange, _narrowed
from shijhon.delivery.resolving import Resolving
from shijhon.delivery.signals import (
    _Changed,
    _Error,
    _Failed,
    _kept,
    _Missing,
    _Preparing,
    _Refused,
    _spared,
    _TimedOut,
    _unfinished,
)
from shijhon.delivery.sources import Source
from shijhon.delivery.traces import _TRACE, _done, _failed_step, _step, _stop

CAP_GRACE = 0.25  # seconds past a client's wait cap before its request is abandoned


@dataclass
class _Checks:
    """The availability checks of one play's routing (``ready_checks``), answered while its
    steps run: they may outlast the step they began in."""

    sources: list[Source]  # those asked
    answers: dict[int, Availability | None] = field(default_factory=dict)
    asked: set[int] = field(default_factory=set)  # answered, failed or timed out
    done: anyio.Event = field(default_factory=anyio.Event)
    ready_seen: anyio.Event = field(default_factory=anyio.Event)  # a check said "ready"

    def answer(self, source: Source) -> str:
        """Its check's answer: "ready", "not now" or "-" (it cannot tell, has no check, or
        has not answered yet)."""
        answer = self.answers.get(source.id) if source.id in self.asked else None
        if answer is None or answer.available is None:
            return "-"
        return "ready" if answer.available else "not now"

    def ready(self, source: Source) -> bool:
        return self.answer(source) == "ready"

    def said_no(self, source: Source) -> bool:
        return self.answer(source) == "not now"

    def hints(self) -> dict[int, str]:
        """The add-on track IDs the checks that said ready gave."""
        return {
            source_id: answer.track_id
            for source_id, answer in self.answers.items()
            if answer is not None and answer.available and answer.track_id
        }


@dataclass
class _Handover:
    """When an add-on whose check says it has the song ready takes over from a step still
    without audio (None: not, or not any more)."""

    at: float | None


def _abandon(pin: Pin) -> None:
    """A link a race published early is not the song's: the requests of others waiting on
    it leave it (they follow the race to its next link or its answer)."""
    pin.gone = True
    for scope in pin.watchers or ():
        scope.cancel()


class Racing(Answering, Resolving):
    async def _ahead_first(
        self,
        track: Track,
        requested: ByteRange | None,
        head: bool,
        cap: float | None,
        failures: list[str],
        first: Source,
        *,
        alone: bool = False,
    ) -> Opened | Pin | None:
        """A fetch ahead at the plan's first add-on alone, as an attempt of a play (its
        timeouts count toward its cooldown, a delivery resets it); None when it cannot
        serve the song; the pin another request's routing of the song found while this one
        waited for it (it is used)."""
        async with self._routing_lock(track.song_id):
            if (pinned := self.pinned(track.song_id)) is not None:
                return pinned
            if first.id in self._recently_failed(track):  # failed for it meanwhile
                failures.append(f"{first.name}: failed for this song a moment ago")
                return None
            opened = await self._try_one(first, track, requested, head, failures, cap)
        if opened is None:
            log.info(
                "fetch ahead %r: %s could not serve it (%s); %s",
                track.title,
                first.name,
                failures[-1] if failures else "no answer",
                "no others: it waited out its turn" if alone else "routing it as usual",
            )
        return opened

    async def _ahead_plan(self, track: Track, tried: set[int]) -> Source | None:
        """The plan's first add-on that can be asked for this song now: on, not cooling
        down, not failed for it a moment ago (``tried``), nor known to lack it or to have
        another recording; None: none (the fetch ahead is routed as usual, still one at a
        time)."""
        for source in await self.registry.streaming():
            if self.registry.cooling(source.id) or source.id in tried:
                continue
            if self._lacks(source, track) or self._known_wrong(source, track):
                continue
            return source
        return None

    async def _run_plan(
        self,
        track: Track,
        requested: ByteRange | None,
        head: bool,
        tried: set[int],
        failures: list[str],
        cap: float | None,
        checking: anyio.abc.TaskGroup,
    ) -> Opened | None:
        """A play's routing by the plan (``_race``): the add-ons of a step start together,
        and the next step's join them once the step has had its time, or once every add-on
        asked so far has ended without audio; those asked keep trying. The first audio
        plays. None: no audio (``failures`` say why).

        With ``ready_checks``, the add-ons that can tell are asked meanwhile whether they
        have the song ready (in ``checking``: the checks may outlast the step they began
        in). One that has joins after ``ready_handover_seconds`` without audio (0: the
        checks are waited for, and it goes first); the steps not begun are arranged by the
        answers: the add-ons that have it ready first, those that have not last, one at a
        time - a stream there most likely fails, and may start a preparation."""
        usable: list[Source] = []
        for source in await self.registry.streaming():
            if source.id in tried:
                continue
            if self.registry.cooling(source.id):
                _step(f"{source.name}: {self._passed_over(source)}")
                continue
            if self._lacks(source, track):
                _done(source)
                tried.add(source.id)
                failures.append(f"{source.name}: did not have it (remembered)")
                _step(f"{source.name}: did not have it (remembered)")
                continue
            usable.append(source)
        if not usable:
            # Every add-on left cools down: they are asked all the same (one may deliver),
            # rather than no audio at once - not one passed over until its operator signs
            # in (it would only say so again).
            cooling = [
                s
                for s in await self.registry.streaming()
                if s.id not in tried
                and self.registry.cooling(s.id)
                and not self.registry.passed_over_for_sign_in(s.id)
                and not self._lacks(s, track)
            ]
            if cooling:
                _step("every add-on cools down: asked all the same")
                usable = cooling
        steps = _steps(usable)
        handover = _Handover(None)
        checks: _Checks | None = None
        if self.settings.ready_checks and len(usable) > 1:
            first = self.settings.ready_handover_seconds <= 0
            # The first step's add-ons start at once: only the others are asked - unless
            # the checks are waited for.
            asked = usable if first else [s for step in steps[1:] for s in step]
            checks = _Checks(asked)
            checking.start_soon(self._check_all, checks, track)
            if first:
                wait = self.settings.availability_timeout_seconds
                if cap is not None:
                    wait = min(wait, cap - self.clock())
                with anyio.move_on_after(max(0.0, wait)):
                    await checks.done.wait()
                steps = self._arranged(steps, checks)
            else:
                handover.at = self.clock() + self.settings.ready_handover_seconds
        trace = _TRACE.get()
        opened = await self._race(track, requested, head, steps, cap, failures, tried, checks,
                                  handover)  # fmt: skip
        if opened is not None:
            return opened
        if not usable:
            _stop("no source to try")
        elif trace is not None and trace.failed == 0:
            rejected = any("a match was rejected" in r for r in failures)
            _stop("no source had it" + (" (a match was rejected)" if rejected else ""))
        else:
            _stop("no source delivered")
        return None

    def _still_asked(self, steps: list[list[Source]]) -> list[list[Source]]:
        """The steps not begun, without the add-ons passed over for sign-in since the plan
        was made (a readiness check said so meanwhile); a step left empty goes, and its
        time with it."""
        kept: list[list[Source]] = []
        for step in steps:
            left = [s for s in step if not self.registry.passed_over_for_sign_in(s.id)]
            for source in step:
                if source not in left:
                    _step(f"{source.name}: {NEEDS_SIGN_IN}")
            if left:
                kept.append(left)
        return kept

    def _arranged(self, steps: list[list[Source]], checks: _Checks) -> list[list[Source]]:
        """The steps left, by the checks' answers: the add-ons that have the song ready
        first, together; those that have not last, one at a time."""
        ready = [s for step in steps for s in step if checks.ready(s)]
        said_no = [s for step in steps for s in step if checks.said_no(s)]
        rest = [[s for s in step if s not in ready and s not in said_no] for step in steps]
        arranged = ([ready] if ready else []) + [step for step in rest if step]
        arranged += [[s] for s in said_no]
        if arranged != steps:
            _step(
                "then, by the checks: "
                + "; ".join(", ".join(s.name for s in step) for step in arranged)
            )
        return arranged

    async def _check_all(self, checks: _Checks, track: Track) -> None:
        """Ask ``checks.sources`` whether they have the song ready; with none that has and
        ``prepare_when_not_ready``, one that has not is asked to prepare it for next time."""
        started = self.clock()

        async def ask(source: Source) -> None:
            if self._known_wrong(source, track):  # another recording there: not counted on
                checks.answers[source.id] = Availability(False)
                checks.asked.add(source.id)
                return
            try:
                with anyio.fail_after(self.settings.availability_timeout_seconds):
                    answer = await source.addon.availability(track.wanted)
                checks.answers[source.id] = answer
                if answer is not None and answer.available:
                    checks.asked.add(source.id)
                    checks.ready_seen.set()
            except AddonError as exc:  # it cannot tell
                # ... and is left alone for a while (a rate limit), or passed over until
                # its operator signs in.
                if exc.kind in ("rate_limited", "sign_in"):
                    self._source_error(source, exc)
            except Exception as exc:  # timeouts and broken answers: it cannot tell
                log.debug("availability check of %s failed: %s", source.name, type(exc).__name__)
            checks.asked.add(source.id)

        try:
            async with anyio.create_task_group() as asking:
                for source in checks.sources:
                    asking.start_soon(ask, source)
        finally:
            checks.done.set()
        states = _states(checks.sources, checks.answers, checks.asked)
        _step(f"checks {self.clock() - started:.1f}s: {states}")
        if self.settings.prepare_when_not_ready and not any(
            checks.ready(s) for s in checks.sources
        ):
            declined = [s for s in checks.sources if checks.said_no(s)]
            if declined:
                self.background(lambda: self._prepare(declined, track))

    async def _race(
        self,
        track: Track,
        requested: ByteRange | None,
        head: bool,
        steps: list[list[Source]],
        cap: float | None,
        failures: list[str],
        tried: set[int],
        checks: _Checks | None,
        handover: _Handover,
    ) -> Opened | None:
        """A play's plan, its steps joining in turn: the add-ons of the first start
        together, and each next step's join them once the step before has had its time
        (``_step_seconds``), or at once when every add-on of the step before (or every one
        asked so far) has ended without audio. The add-ons asked keep trying, each until the
        client's wait cap (with none, its own time). The first whose audio comes plays - its
        link is kept for the song; the others are stopped: their links are not kept (the
        requests of others waiting on one published early leave it: ``Pin.watchers``), a
        DASH join one of them began stops unless another request waits for it, and one past
        its step's time and slow for its usual time (``_slow_now``) counts a timeout. With
        ``checks``, an add-on that has the song ready joins once the ``handover`` moment has
        passed, and the steps not begun are arranged by the answers. None: no audio."""
        begun = self.clock()
        pending = [list(step) for step in steps]
        scopes: dict[int, anyio.CancelScope] = {}
        starts: dict[int, float] = {}  # when each add-on asked began (its step's start)
        times: dict[int, float] = {}  # the time of each one's step
        order: list[Source] = []  # the add-ons asked, in the order they joined
        pins: dict[int, Pin] = {}
        # Links whose attempt ended without audio but that stay (``_kept``: a DASH join
        # going on, audio not asked for in time at the add-on's limits, audio this request
        # refused).
        kept: list[Pin] = []
        published: list[Pin] = []  # links made the song's before their audio came
        over: set[int] = set()  # attempts that ended by themselves
        first: list[tuple[Source, Pin, Opened]] = []
        nudge = [anyio.Event()]  # set when an attempt ends or audio comes
        own_waits: dict[int, pacing.Waits] = {}  # each one's waits at its own limits
        lasts: set[int] = set()  # the add-ons of the plan's last step
        latest: list[int] = []  # the add-ons of the step that joined last

        def running() -> list[Source]:
            return [s for s in order if s.id not in over]

        def unpublish(pin: Pin) -> None:
            """A link published early that is not the song's after all (it failed, or a
            fresh one replaces it): dropped at once - unless it stays (``kept``)."""
            if any(pin is other for other in published) and all(pin is not k for k in kept):
                published[:] = [other for other in published if other is not pin]
                self.forget(track.song_id, pin)
                _abandon(pin)

        def end(source: Source) -> None:
            over.add(source.id)
            nudge[0].set()

        async def run(source: Source) -> None:
            answer = checks.answer(source) if checks is not None else "-"
            started = self.clock()
            until = cap if cap is not None else started + self._seconds(source)
            # The wait cap ends it, taking more than a moment of its own time: cut short.
            capped = cap is not None and started + self._seconds(source) - cap > CUT_SECONDS
            hint = (checks.hints() if checks is not None else {}).get(source.id)
            relinked = False
            _RACING.set(True)  # (this task's own context: not the caller's)
            # In a play an app waits on, its requests for the song may take until the app
            # stops waiting, beyond its client's timeout: it tries many in parallel, and its
            # own time is a download's. Only until the song starts: then (its DASH join's
            # later segments) the client's own timeout again.
            longest = None if cap is None else (lambda: 0.0 if first else cap - self.clock())
            with scopes[source.id], pacing.watched() as waits, pacing.lasting(longest):
                own_waits[source.id] = waits
                try:
                    while True:
                        begun_link = self.clock()
                        pin = await self._resolve_at(
                            source, track, max(0.01, until - begun_link), hint, cap=cap,
                            until=until,
                        )  # fmt: skip
                        pins[source.id] = pin
                        if not first and all(s is source for s in running()):
                            # Nothing to race (yet): the link is the song's at once, so
                            # requests waiting for it read it side by side (it is dropped
                            # again when its audio does not come, and another's audio that
                            # comes first takes its place).
                            pin.by = _TRACE.get()
                            pin.watchers = []
                            self._remember(track.song_id, pin)
                            published.append(pin)
                        asked = self.clock()
                        ask = self._probed(pin, requested, head)
                        try:
                            opened = await self._request(pin, ask, head, until)
                        except _Changed as exc:
                            # Its link expired or changed before its audio came (an HTTP
                            # 403, 410 or 412, a DASH segment's): the add-on gives a fresh
                            # one, as for a play's own link - asked again while its time
                            # lasts.
                            if self.clock() >= until or relinked:
                                raise
                            relinked = True  # (once: an add-on whose links keep failing fails)
                            self._link_failed(pin, exc, True)
                            unpublish(pin)  # (the fresh one is published as this one was)
                            _failed_step(f"{source.name}: {exc} {self.clock() - asked:.1f}s,"
                                         " asked for a new link")  # fmt: skip
                            continue
                        break
                    opened = await self._verify(pin, opened, track, ask, until, cap)
                    opened = await _tested(pin, opened)
                    opened = _narrowed(opened, ask, requested, pin.size)
                except _Missing as exc:
                    _done(source)
                    tried.add(source.id)
                    self._record(source, answer, False, self.clock() - started - exc.waited)
                    failures.append(f"{source.name}: {exc}")
                    _step(f"{source.name}: {exc} {self.clock() - started:.1f}s")
                    if exc.absent:
                        self._missed(source, track)
                except _Changed as exc:
                    _done(source)
                    tried.add(source.id)
                    self._link_failed(pins[source.id], exc, True)
                    unpublish(pins[source.id])
                    self._record(source, answer, False, self.clock() - started - exc.waited)
                    failures.append(f"{source.name}: {exc}")
                    _failed_step(f"{source.name}: {exc} {self.clock() - started:.1f}s")
                except _Failed as exc:
                    if source.id in pins:  # its link's or its audio's (its lookup's: counted)
                        self._failure(source, exc, pins[source.id])
                        if _kept(exc):
                            kept.append(pins[source.id])
                        unpublish(pins[source.id])
                    _done(source, cut=capped and isinstance(exc, _TimedOut), slow=_unfinished(exc),
                          preparing=isinstance(exc, _Preparing))  # fmt: skip
                    tried.add(source.id)
                    if not _spared(exc):
                        self._record(source, answer, False, self.clock() - started - exc.waited)
                    failures.append(f"{source.name}: {exc}")
                    self._count_timeout(source, exc)
                    (_step if isinstance(exc, _Refused) else _failed_step)(
                        f"{source.name}: {exc} {self.clock() - started:.1f}s"
                    )
                except Exception as exc:  # a broken add-on must not break playback
                    reason = f"unexpected {type(exc).__name__}"
                    log.warning("source %s failed: %s", source.name, reason)
                    self._failure(source, _Error(reason))
                    _done(source)
                    tried.add(source.id)
                    failures.append(f"{source.name}: {reason}")
                    if source.id in pins:
                        unpublish(pins[source.id])
                else:
                    if first:  # another one's audio came first: not used
                        with anyio.CancelScope(shield=True):
                            await opened.close()
                        _step(f"{source.name}: audio after {self.clock() - started:.1f}s,"
                              f" {first[0][0].name}'s came first")  # fmt: skip
                    else:
                        self._delivered(pin, opened, asked)
                        took = self.clock() - started - opened.waited
                        self._record(source, answer, True, took)
                        pin.won = True
                        first.append((source, pin, opened))
                        for other, scope in scopes.items():
                            if other != source.id:
                                scope.cancel()
                        if len(order) > 1 or ((trace := _TRACE.get()) is not None and trace.steps):
                            _step(
                                f"{source.name}: lookup {pin.lookup_seconds:.1f}s, link"
                                f" {pin.link_seconds:.1f}s, first byte {self.clock() - asked:.1f}s"
                            )
                end(source)

        def join(step: list[Source], racing: anyio.abc.TaskGroup, planned: bool = True) -> float:
            """Start ``step``'s add-ons (``planned``: a step of the plan, not the add-ons
            that have the song ready); when the next step joins."""
            now = self.clock()
            seconds = self._step_seconds(step)
            names = ", ".join(s.name for s in step)
            if order:
                _step(f"at {now - begun:.1f}s, joining: {names}")
            elif len(step) > 1:
                _step(f"together: {names}")
            if planned:
                latest[:] = [source.id for source in step]
            for source in step:
                scopes[source.id] = anyio.CancelScope()
                starts[source.id], times[source.id] = now, seconds
                if not pending:
                    lasts.add(source.id)
                order.append(source)
                racing.start_soon(run, source)
            trace = _TRACE.get()
            if trace is not None:  # what it left, for a routing continuing it
                trace.left.planned = True
                trace.left.order = [s.id for later in pending for s in later]
                trace.left.hints = checks.hints() if checks is not None else {}
            return now + seconds

        def settle() -> None:
            """The add-ons still trying when the race ended, stopped: also when the caller
            gave up (its wait cap's grace), so that what they did is counted before the
            client's answer."""
            winner = first[0] if first else None
            for pin in list(published):
                if winner is not None and pin is winner[1]:
                    continue
                if winner is None:
                    unpublish(pin)  # (not the song's: no audio came from it)
                else:  # (the winner's link takes its place)
                    self.forget(track.song_id, pin)
                    _abandon(pin)
            for source in order:
                if source.id in over:
                    continue
                # Stopped: another add-on's audio came first, or its attempt did not end at
                # the wait cap by itself.
                over.add(source.id)
                if (link := pins.get(source.id)) is not None:
                    self._let_go(link)
                tried.add(source.id)
                trying = self.clock() - starts[source.id]
                if winner is not None:
                    _done(source, slow=True)
                    waits = own_waits.get(source.id)
                    held = 0.0 if waits is None else waits.seconds
                    if waits is not None and waits.since is not None:
                        held += max(0.0, time.monotonic() - waits.since)
                    slow = self._slow_now(
                        source, trying - held, times[source.id], source.id in lasts
                    )
                    if slow:
                        self.registry.failed(source, "timeout")
                        self._record(source, "-", False, trying - held)
                        self._slow(source)
                    counted = ", slow: counted toward its cooldown" if slow else ""
                    _step(f"{source.name}: stopped after {trying:.1f}s, {winner[0].name}'s audio"
                          f" came first{counted}")  # fmt: skip
                else:
                    _done(source)
                    self.registry.failed(source, "timeout")
                    failures.append(f"{source.name}: timeout")
                    self._slow(source)
                    _failed_step(f"{source.name}: timeout {trying:.1f}s")

        waited_ready = False
        # Each attempt ends at the wait cap by itself; this is in case one does not - before
        # the caller gives up (``CAP_GRACE``).
        hard = (cap if cap is not None else float("inf")) + CAP_GRACE / 2
        try:
            async with anyio.create_task_group() as racing:
                pending = self._still_asked(pending)
                next_at = join(pending.pop(0), racing) if pending else float("inf")
                while True:
                    nudge[0] = anyio.Event()
                    if first:
                        break
                    now = self.clock()
                    if not running() and not pending:
                        break  # every add-on asked ended without audio
                    if now >= hard or (cap is not None and now >= cap and not running()):
                        break
                    ended = bool(latest) and all(i in over for i in latest)
                    if pending and (now >= next_at or not running() or ended):
                        # The step before has had its time, or every add-on of it (or every
                        # one asked) has ended: the next one joins (by the checks' answers
                        # so far).
                        if checks is not None and checks.answers:
                            pending = self._arranged(pending, checks)
                        pending = self._still_asked(pending)
                        if not pending:  # (each one left said it needs sign-in meanwhile)
                            continue
                        if cap is not None and cap <= now:
                            break
                        next_at = join(pending.pop(0), racing)
                        continue
                    at = handover.at if checks is not None else None
                    if checks is not None and at is not None and now >= at:
                        ready = [s for later in pending for s in later if checks.ready(s)]
                        if ready:
                            # An add-on that has the song ready joins now.
                            handover.at = None
                            pending = [[s for s in later if s not in ready] for later in pending]
                            pending = [later for later in pending if later]
                            _step(f"{', '.join(s.name for s in ready)}: has it ready")
                            join(ready, racing, planned=False)
                            continue
                        if checks.done.is_set():
                            handover.at = None  # none has it ready: the plan goes on
                        waited_ready = checks.ready_seen.is_set()  # (none of use: wait on)
                    wake = min(next_at if pending else hard, hard)
                    if at is not None and at > now:
                        wake = min(wake, at)
                    with anyio.move_on_after(max(0.0, wake - now)):
                        if checks is not None and at is not None and now >= at:
                            # The first "ready" answer, or all of them.
                            seen = [] if waited_ready else [checks.ready_seen]
                            await _either(nudge[0], checks.done, *seen)
                        else:
                            await nudge[0].wait()
                racing.cancel_scope.cancel()
        except BaseException:
            # The caller gave up (or something broke): a delivered response must not leak.
            if first:
                with anyio.CancelScope(shield=True):
                    await first[0][2].close()
            raise
        finally:
            settle()
        winner = first[0] if first else None
        trace = _TRACE.get()
        if trace is not None and winner is not None:
            trace.left.order = []
        if winner is None:
            if trace is not None:
                trace.left.order = [s.id for later in pending for s in later]
            if cap is not None and cap <= self.clock():
                failures.append("the wait ran out")
                _stop("the wait cap was reached")
            if kept:
                # A link that stays is the song's (the first asked), as one found one
                # add-on at a time is: a client's retry asks it again - and gets the file
                # its DASH join goes on to make, or waits for that join.
                ordered = sorted(kept, key=lambda p: order.index(p.source))
                ordered[0].by = _TRACE.get()
                self._remember(track.song_id, ordered[0])
            return None
        _, pin, opened = winner
        pin.by = _TRACE.get()
        self._remember(track.song_id, pin)
        # The play's file is the winner's - never a racer's that answered before it and was
        # refused or stopped: its later ranges stay on it.
        self._learned(pin.song_id, known_of(pin))
        return opened

    async def _try_one(
        self,
        source: Source,
        track: Track,
        requested: ByteRange | None,
        head: bool,
        failures: list[str],
        cap: float | None = None,
    ) -> Opened | None:
        """One add-on's attempt, given up after its step's time, or earlier when the
        client's wait cap comes first. A timeout is recorded as a failure (also one the cap
        cut short) and counts toward its cooldown."""
        full = self._seconds(source)
        limit = full if cap is None else min(full, cap - self.clock())
        if limit <= 0:
            failures.append(f"{source.name}: no time left")
            return None
        capped = full - limit > CUT_SECONDS  # the wait cap ends it: it may still be preparing
        deadline = self.clock() + limit
        started = self.clock()
        try:
            pin = await self._resolve_at(source, track, limit)
        except _Missing as exc:
            _done(source)
            self._record(source, "-", False, self.clock() - started - exc.waited)
            failures.append(f"{source.name}: {exc}")
            _step(f"{source.name}: {exc} {self.clock() - started:.1f}s")
            if exc.absent:
                self._missed(source, track)
            return None
        except _Failed as exc:  # recorded by _resolve_at (as far as it is a failure)
            _done(source, cut=capped and isinstance(exc, _TimedOut), slow=_unfinished(exc),
                  preparing=isinstance(exc, _Preparing))  # fmt: skip
            if not _spared(exc):
                self._record(source, "-", False, self.clock() - started - exc.waited)
            failures.append(f"{source.name}: {exc}")
            self._count_timeout(source, exc)
            _failed_step(f"{source.name}: {exc} {self.clock() - started:.1f}s")
            return None
        asked = self.clock()
        try:
            ask = self._probed(pin, requested, head)
            opened = await self._request(pin, ask, head, deadline)
            opened = await self._verify(pin, opened, track, ask, deadline, cap)
            if requested is None or requested.at_zero:
                opened = await _tested(pin, opened)
            opened = _narrowed(opened, ask, requested, pin.size)
            self._delivered(pin, opened, asked)
        except _Changed as exc:
            _done(source)
            self._link_failed(pin, exc, True)
            self._record(source, "-", False, self.clock() - started - exc.waited)
            failures.append(f"{source.name}: {exc}")
            _failed_step(f"{source.name}: {exc} {self.clock() - started:.1f}s")
            return None
        except _Failed as exc:
            # (Its DASH join going on: a retry asks it again, and joins the same join.)
            _done(source, cut=capped and isinstance(exc, _TimedOut), slow=_unfinished(exc))
            self._failure(source, exc)
            if not _spared(exc):
                self._record(source, "-", False, self.clock() - started - exc.waited)
            failures.append(f"{source.name}: {exc}")
            self._count_timeout(source, exc)
            (_step if isinstance(exc, _Refused) else _failed_step)(
                f"{source.name}: {exc} {self.clock() - started:.1f}s"
            )
            return None
        self._record(source, "-", True, self.clock() - started - opened.waited)
        pin.by = _TRACE.get()
        self._remember(track.song_id, pin)
        return opened


def _states(sources: list[Source], answers: dict[int, Availability | None], asked: set[int]) -> str:
    """The availability checks' answers for a log line."""

    def state(source: Source) -> str:
        if source.id not in asked:
            return "no answer yet"
        answer = answers.get(source.id)
        if answer is None or answer.available is None:
            return "cannot tell"
        return "ready" if answer.available else "not now"

    return ", ".join(f"{s.name} {state(s)}" for s in sources)


def _refuse(kind: str | None, kbps: int | None) -> None:
    """Raise :class:`_Refused` when the request's own test (``Deliverer.open``'s
    ``accept``) does not take audio of this format and bitrate."""
    accept = _ACCEPT.get()
    why = None if accept is None else accept(kind, kbps)
    if why is not None:
        raise _Refused(why)


async def _tested(pin: Pin, opened: Opened) -> Opened:
    """Audio opened at byte zero, as the request's own test takes it, by what its first
    bytes told (``_verify``) - refused and closed when it does not do. A probe whose link
    is not read yet (a HEAD) has nothing to tell by: it passes."""
    if _ACCEPT.get() is None or opened.status not in (200, 206):
        return opened
    if opened.body is None and not pin.checked:
        return opened
    try:
        _refuse(opened.kind, opened.kbps)
    except _Refused:
        await _closed(opened)
        raise
    return opened


def _steps(sources: list[Source]) -> list[list[Source]]:
    """``sources`` (in the plan's order) by their steps."""
    steps: list[list[Source]] = []
    for source in sources:
        if steps and steps[-1][0].step == source.step:
            steps[-1].append(source)
        else:
            steps.append([source])
    return steps

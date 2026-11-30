"""Routing a request: its link pinned or borrowed, one routing of a song at a time, the
client's wait cap, the plan walked, and what a routing that ended without audio left.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator
from functools import partial

import anyio

from shijhon.delivery import pacing
from shijhon.delivery.plays import (
    _NOT_FOR_DOWNLOAD,
    _PLAY,
    _WAITED,
    CUT_SECONDS,
    Opened,
    Pin,
    Track,
    _earliest,
    _either,
    _holds,
    _left_out,
    known_of,
    log,
)
from shijhon.delivery.racing import CAP_GRACE, Racing, _refuse, _tested
from shijhon.delivery.ranges import ByteRange, _narrowed
from shijhon.delivery.signals import (
    NoSource,
    PinBroken,
    _Changed,
    _Cooling,
    _Failed,
    _kept,
    _Left,
    _Other,
    _Paced,
    _Refused,
    _Shared,
    _SignIn,
    _spared,
    _TimedOut,
    _unfinished,
    _Unusable,
    _Wrong,
)
from shijhon.delivery.sources import Source
from shijhon.delivery.traces import _TRACE, Trace, _done, _failed_step, _step, _stop


def _until_started(pin: Pin, cap: float, clock: Callable[[], float]) -> float:
    """The time a request on a race's link may take: until the client's wait, until the
    link's audio came."""
    return 0.0 if pin.delivered else cap - clock()


# How urgent a request's add-on work is at the add-ons' limits: the song being played
# first, then a client's fetches ahead, then warm-ahead.
_URGENCIES = {"ahead": pacing.QUEUED, "alone": pacing.QUEUED, "warm": pacing.WARM}


class Router(Racing):
    async def _open(
        self,
        track: Track,
        range_header: str | None,
        *,
        head: bool,
        budget: float | None,
        purpose: str,
        waited: float = 0.0,
        resume: bool = False,
    ) -> Opened:
        with self._urgent(track, purpose, head):
            return await self._open_capped(
                track, range_header, head=head, budget=budget, purpose=purpose,
                waited=waited, resume=resume,
            )  # fmt: skip

    @contextlib.contextmanager
    def _urgent(self, track: Track, purpose: str, head: bool) -> Iterator[None]:
        """The request's urgency at the add-ons' limits, for all its add-on work: the
        caller's when it set one (a queued download), else by what the request is - the
        song being played (a play, a seek) first, then a client's fetches ahead and its
        probes (a HEAD), then warm-ahead. Requests for the same song already under way
        become as urgent as this one: a play that waits for its own warm-ahead's routing
        does not wait behind other background work with it."""
        mine = pacing.current()
        if mine is None:
            level = _URGENCIES.get(purpose, pacing.PLAY)
            mine = pacing.Urgency(max(level, pacing.QUEUED) if head else level)
        under_way = self._urgencies.setdefault(track.key, [])
        for other in under_way:
            other.raise_to(mine.level)
        under_way.append(mine)
        try:
            with pacing.urgent(mine):
                yield
        finally:
            under_way.remove(mine)
            if not under_way and self._urgencies.get(track.key) is under_way:
                del self._urgencies[track.key]

    async def _open_capped(
        self,
        track: Track,
        range_header: str | None,
        *,
        head: bool,
        budget: float | None,
        purpose: str,
        waited: float = 0.0,
        resume: bool = False,
    ) -> Opened:
        requested = ByteRange.parse(range_header)
        if (requested is None or requested.at_zero) and budget is None:
            # A client waiting for its first byte waits at most max_wait_seconds in all,
            # including any wait for a routing another request (a warm-ahead) holds, and a
            # fetch ahead's wait for its turn.
            wait = max(0.5, self.settings.max_wait_seconds - waited)
            trace = _TRACE.get()
            if trace is not None:
                trace.capped = True
            # The sources' own deadlines end at the cap; this scope is a moment later, so
            # that a timeout at the cap is recorded as one (a primary's counts toward its
            # cooldown) before the client gets its answer.
            with anyio.move_on_after(wait + CAP_GRACE):
                return await self._route(
                    track, requested, head, budget, self.clock() + wait, purpose, resume
                )
            _stop(f"the wait cap was reached ({wait:g}s)")
            raise NoSource([f"no first byte within {wait:g}s"])
        return await self._route(track, requested, head, budget, None, purpose, resume)

    async def _route(
        self,
        track: Track,
        requested: ByteRange | None,
        head: bool,
        budget: float | None,
        cap: float | None,
        purpose: str,
        resume: bool = False,
    ) -> Opened:
        """Find a source and open the request. ``cap``: when a waiting client's first byte
        must have arrived, whatever the sources' own budgets."""
        since = self.clock()
        return await self._route_from(track, requested, head, budget, cap, purpose, since, resume)

    async def _route_from(
        self,
        track: Track,
        requested: ByteRange | None,
        head: bool,
        budget: float | None,
        cap: float | None,
        purpose: str,
        since: float,
        resume: bool = False,
    ) -> Opened:
        """``_routing`` with a task group for a play's availability checks (``_run_plan``):
        they may outlast the step they began in, and order the steps left once they answer -
        until the routing ends."""
        error: Exception | None = None
        opened: Opened | None = None
        try:
            async with anyio.create_task_group() as checking:
                try:
                    opened = await self._routing(
                        track, requested, head, budget, cap, purpose, since, resume, checking
                    )
                except Exception as exc:  # raised as itself, not as a group
                    error = exc
                    if isinstance(exc, NoSource):  # before the group's exit lets others run
                        self._routing_failed(track, requested, purpose, exc)
                finally:
                    checking.cancel_scope.cancel()
        except BaseException:
            # Canceled while the group ended (the client's wait cap): no response leaks.
            if opened is not None:
                with anyio.CancelScope(shield=True):
                    await opened.close()
            raise
        if error is not None:
            raise error
        assert opened is not None
        return opened

    async def _routing(
        self,
        track: Track,
        requested: ByteRange | None,
        head: bool,
        budget: float | None,
        cap: float | None,
        purpose: str,
        since: float,
        resume: bool,
        checking: anyio.abc.TaskGroup,
    ) -> Opened:
        at_zero = requested is None or requested.at_zero
        if budget is None:
            budget = await self._walk_seconds() if at_zero else self.settings.seek_timeout_seconds
        # ``loose``: when the routing's budget ends if no wait cap ends it first - a source
        # the cap takes more than a moment of that from is cut short, not failed.
        loose = self.clock() + budget
        deadline = _earliest(loose, cap)
        if not at_zero and cap is None:
            cap = deadline  # a seek waits at most its timeout, add-ons' own budgets too
        # A download-first fetch: not the sources that ask not to be used for downloads -
        # nor a link found at one of them.
        excluded = _left_out()
        tried: set[int] = set(excluded)
        failures: list[str] = [note for _, note in _NOT_FOR_DOWNLOAD.get()]

        def pinned() -> Pin | None:
            found = self.pinned(track.song_id)
            return None if found is not None and found.source.id in excluded else found

        pin = pinned()
        plan: tuple[list[Source], dict[int, str]] | None = None
        resolved = False  # the pin was just resolved by a resumed routing
        left = None
        if resume and pin is None and at_zero:
            left = self._resumable(track.song_id)
            if left is not None and purpose == "alone":
                # A fetch ahead that waited out its turn goes to the first add-on alone:
                # not again when that routing is done with it, only when it was cut short.
                if await self._first_done(left):
                    _stop(
                        "a fetch ahead that waited out its turn: the first add-on could not"
                        " serve it a moment ago"
                    )
                    raise NoSource(["the first add-on could not serve it a moment ago"])
                left = None
        if left is None and pin is None and at_zero:
            # A retry of a song that failed a moment ago: not the sources that failed for it
            # (or lacked it) then - the others; after the window, all again.
            await self._skip_failed(track, tried)
        fetching_ahead = left is None and pin is None and at_zero and purpose in ("ahead", "alone")
        ahead = await self._ahead_plan(track, tried) if fetching_ahead else None
        alone = fetching_ahead and purpose == "alone"
        if ahead is None and alone:
            # It waited out its turn: the first add-on alone, which cannot serve it now
            # (cooling down, or it lacks the song) - no others side by side with the
            # client's other fetches ahead.
            _stop("a fetch ahead that waited out its turn: the first add-on cannot serve it")
            raise NoSource(["the first add-on cannot serve it now"])
        if ahead is not None:
            # A client's fetch ahead of the song it plays: the plan's first add-on alone,
            # without availability checks; if it cannot serve the song, the song is routed
            # as usual below, one add-on at a time (it is not asked again) - unless the fetch
            # waited out its turn ("alone": no others, so fetches ahead never run side by
            # side).
            first = await self._ahead_first(
                track, requested, head, cap, failures, ahead, alone=purpose == "alone"
            )
            if isinstance(first, Pin):
                # Another request's routing found the song while this one waited for it:
                # its link, on the terms that routing gave it.
                pin = first
            elif first is not None:
                return first
            elif purpose == "alone":
                raise NoSource(failures)
            else:
                tried.add(ahead.id)  # its attempt recorded what it left (_try_one)
                loose = self.clock() + budget
                deadline = _earliest(loose, cap)
        races = at_zero and purpose == "play" and _WAITED.get()
        if left is None and pin is None and races:
            # Another request routes the song now: its link as soon as it has one (a step
            # of one add-on publishes it before its first byte, as the request reads it side
            # by side), else its lock (``_run_plan`` below; a race publishes its winner).
            key = self._provisional.get(track.song_id, track.song_id)
            holding = self.clock()
            while pin is None and self._resolving.held(key):
                published = self._published.setdefault(track.song_id, anyio.Event())
                with anyio.move_on_after(0.1):
                    await published.wait()
                pin = pinned()
                if not published.is_set() and self._published.get(track.song_id) is published:
                    del self._published[track.song_id]  # (only a link sets it)
            if self.clock() - holding >= 0.5:
                _step(
                    f"waited {self.clock() - holding:.1f}s for another request's routing of"
                    " this song"
                )
        if left is not None:
            # The song's routing that ended without audio a moment ago, continued.
            async with self._routing_lock(track.song_id):
                pin = pinned()
                if pin is None:
                    self._shared_failure(track.song_id, since)
                    left = self._resumable(track.song_id) or left  # the newest, after the wait
                    loose = self.clock() + budget
                    deadline = _earliest(loose, cap)
                    plan = await self._left_plan(left)
                    tried |= left.done
                    names = ", ".join(s.name for s in plan[0]) or "nothing left to try"
                    _step(f"continuing its routing of {self.clock() - left.at:.1f}s ago: {names}")
                    if not plan[0]:
                        failures.append(
                            "nothing left to try: each source failed or lacked it a moment ago"
                        )
                    pin = await self._resolve_held(
                        track, deadline, tried, failures, plan=plan, cap=cap
                    )
                    resolved = True
        elif pin is None and races:
            # A song someone waits for: the plan, the add-ons of a step together. One routing
            # per track at a time: a concurrent request (the play a warm-ahead prepares,
            # HEAD and GET) waits for it and uses its link instead of asking again.
            holding = self.clock()
            async with self._routing_lock(track.song_id):
                waited = self.clock() - holding
                if waited >= 0.5:
                    _step(f"waited {waited:.1f}s for another request's routing of this song")
                pin = pinned()
                if pin is None:
                    self._shared_failure(track.song_id, since)
                    await self._skip_failed(track, tried)  # also a routing waited for
                    # The availability checks may outlast a step (they run in ``checking``).
                    opened = await self._run_plan(
                        track, requested, head, tried, failures, cap, checking
                    )
                    if opened is not None:
                        return opened
                    raise NoSource(failures)
        play = _PLAY.get()
        known = None if at_zero else (play.known if play is not None else None)
        if known is None and not at_zero:
            known = self._known.get(track.song_id)
        if known is not None and pin is not None and not _holds(pin, known):
            pin = None  # another request's link to another file: the play looks for its own
        foreign: list[Pin] = []  # links found to be other files than a continuing play's
        renewed = False  # the deadline renewed once for another routing's pin
        owner: Trace | None = None  # the routing whose link failed for this request too
        failed_link: Pin | None = None
        while True:
            fresh = pin is None or resolved
            resolved = False
            if pin is None and owner is not None:
                # Another request's routing found the link that failed here: it goes on to
                # its next source - its link or its answer, not a routing of this one's.
                until = cap if cap is not None else deadline
                pin = await self._after(owner, track, until, tried, failed_link)
                owner = None
                renewed = False  # the wait used this request's budget again
                fresh = pin is None
                if pin is None:  # routing on its own: a budget of its own, once
                    loose = max(loose, self.clock() + budget)
                    deadline = _earliest(loose, cap)
            if pin is None and at_zero and purpose == "alone":
                # A fetch ahead that waited out its turn and used another request's link,
                # which failed: the first add-on alone, never the others.
                _stop("a fetch ahead that waited out its turn: the link it used failed")
                raise NoSource(failures or ["the link it used failed"])
            if pin is None:
                if known is not None:
                    # Continuing a play whose pin expired (a paused song): the source it
                    # started from first, then the others.
                    plan = await self._continuing(known, tried)
                try:
                    pin = await self._resolve(
                        track, deadline, tried, failures, plan=plan, cap=cap, since=since,
                        own=None if known is None else known.source_id, holding=known,
                        foreign=foreign,
                    )  # fmt: skip
                except NoSource as exc:
                    if known is not None:
                        raise PinBroken(str(exc)) from None
                    raise
            # A link found while this request ran - by its own routing (``fresh``) or by
            # another request's it waited for - has the terms that routing gave it: its
            # step's time. One pinned before the request has its step's time from now.
            new = fresh or pin.created >= since
            if pin.by is not _TRACE.get():
                # Another routing found it: this request waited, which used up its own
                # budget - its first byte gets a budget of its own, once.
                fresh = False  # that routing's steps, stats and log line
                if at_zero and not renewed:
                    renewed = True
                    loose = max(loose, self.clock() + budget)
                    deadline = _earliest(loose, cap)
            if new and pin.first_byte_by is not None and not (pin.delivered and not fresh):
                # Its step's time, for resolution and first byte. (Not for a link whose
                # audio came already, at another request's routing - a step of the plan
                # keeps its link only once its audio is there: this request waited for that
                # and gets its step's time from now, below.)
                limit = pin.first_byte_by
                wanted = limit if pin.own_by is None else pin.own_by
                loose, deadline = max(loose, wanted), max(deadline, limit)
            elif at_zero:
                step = self._seconds(pin.source)
                limit = min(deadline, self.clock() + step)
                wanted = min(loose, self.clock() + step)
            else:
                limit = wanted = deadline
            asked = self.clock()
            # The wait cap took more than a moment of the time it had (its own budget, or
            # its share): cut short - it may still be preparing the song.
            capped = cap is not None and wanted - limit > CUT_SECONDS
            try:
                if pin.wrong is not None:  # rejected by a request at once: not asked again
                    raise _Wrong(pin.wrong)
                if at_zero and pin.checked:  # what its first bytes tell is known already
                    _refuse(pin.kind, pin.kbps)
                ask = self._probed(pin, requested, head)
                # Another request's race published the link before its audio: this request
                # leaves it once that race goes on without it (``_abandon``: another add-on's
                # audio came first, or the link failed) and follows the race.
                watched = pin.watchers if pin.by is not _TRACE.get() else None
                leaving = anyio.CancelScope()
                if watched is not None:
                    watched.append(leaving)
                    if pin.gone:
                        leaving.cancel()
                answered: Opened | None = None
                # (On a race's link, as the race's own request: until the client's wait.)
                # (Only a play an app waits on: not a download or a fetch ahead on it.)
                playing = at_zero and purpose == "play" and _WAITED.get()
                longest = (
                    None
                    if watched is None or cap is None or not playing
                    else partial(_until_started, pin, cap, self.clock)
                )
                try:
                    with leaving, pacing.lasting(longest):
                        # A continuing play: only the file it started with will do - checked
                        # on the link's answer, for this request alone (the link may be a new
                        # play's, to another file; what is known of it may change while this
                        # one waits).
                        answered = await self._request(pin, ask, head, limit, known, mine=fresh)
                finally:
                    if watched is not None and leaving in watched:
                        watched.remove(leaving)
                if answered is None:
                    raise _Left
                opened = answered
                opened = await self._verify(pin, opened, track, ask, limit, cap)
                if at_zero:
                    opened = await _tested(pin, opened)
                opened = _narrowed(opened, ask, requested, pin.size)
                self._delivered(pin, opened, asked)
                if pin.song_id != track.song_id and opened.status in (200, 206):
                    # A link kept under both of the song's names (``_names``), found under
                    # the other one: what this request played from is known under its own
                    # name too - its next seek is held to this file, not to the one an
                    # earlier play under this name started with. (What the other name
                    # knows, and a seek going on has read, stay as they are.)
                    self._learned(
                        track.song_id,
                        known_of(pin),
                    )
                if fresh and at_zero:  # the attempt's record (its waits at the limits out)
                    took = pin.looked_before + pin.lookup_seconds + pin.link_seconds
                    took += self.clock() - asked - opened.waited
                    self._record(pin.source, pin.answer, True, took)
                trace = _TRACE.get()
                if fresh and at_zero and trace is not None and trace.steps:
                    _step(
                        f"{pin.source.name}: lookup {pin.lookup_seconds:.1f}s, link"
                        f" {pin.link_seconds:.1f}s, first byte {self.clock() - asked:.1f}s"
                    )
                if known is not None and fresh:
                    log.info(
                        "continuing %r at %s with a new link to the same file",
                        track.title,
                        pin.source.name,
                    )
                return opened
            except _Left:
                _step(f"{pin.source.name}: left after {self.clock() - asked:.1f}s, another"
                      " request's routing went on without it")  # fmt: skip
                # Its DASH join, which that race let go while this request still waited for
                # it, stops now unless yet another request waits for it.
                self._let_go(pin)
                if pin.by is not None:
                    owner, failed_link = pin.by, pin
                pin = None
                continue
            except _Other as exc:
                # Another request's link, to another file: left alone; the play's own file
                # is looked for.
                failures.append(f"{pin.source.name}: {exc}")
                foreign.append(pin)
                pin = None
            except _Changed as exc:
                if at_zero and (by := self._routing_on(pin, since)) is not None:
                    owner, failed_link = self._borrowed(pin, exc, failures, asked, by), pin
                    pin = None
                    continue
                self.forget(track.song_id, pin)
                failures.append(f"{pin.source.name}: {exc}")
                if new:  # counted once per link
                    self._link_failed(pin, exc, known is None)
                if fresh and at_zero:  # the attempt's record
                    took = pin.looked_before + pin.lookup_seconds + pin.link_seconds
                    took += self.clock() - asked - exc.waited
                    self._record(pin.source, pin.answer, False, took)
                if at_zero:
                    _failed_step(
                        f"{pin.source.name}: {exc} (lookup {pin.lookup_seconds:.1f}s, link"
                        f" {pin.link_seconds:.1f}s, then {self.clock() - asked:.1f}s)"
                    )
                    log.info(
                        "representation changed at %s (%s); re-resolving", pin.source.name, exc
                    )
                elif known is None:
                    raise PinBroken(str(exc)) from None
                elif new:  # a new link without the play's representation: not here
                    tried.add(pin.source.id)
                # Otherwise the play's own link expired: its source gets a fresh one first.
                pin = None  # the same source may give a fresh URL; it is not excluded
            except _Failed as exc:
                # A timeout is this request's own (its share of the budget), not the link's:
                # it routes on as before; another recording or an error is the link's. So is
                # audio this request refused (``accept``): the link stays for others.
                link = not isinstance(exc, (_TimedOut, _Refused))
                if at_zero and link and (by := self._routing_on(pin, since)) is not None:
                    owner, failed_link = self._borrowed(pin, exc, failures, asked, by), pin
                    pin = None
                    continue
                if not _kept(exc):  # (not asked for in time, still joining, refused: it stays)
                    self.forget(track.song_id, pin)
                if new:  # a link found for this request: its error counts, once a link
                    self._failure(pin.source, exc, pin)
                    if fresh and at_zero:
                        self._count_timeout(pin.source, exc)
                elif not isinstance(exc, (_Wrong, _Unusable, _Paced, _Cooling, _Refused, _SignIn)):
                    # Its old link's failure (not the add-on's) - not a sign-in its operator
                    # owes.
                    self.registry.failed(pin.source, str(exc))
                if fresh and at_zero and not _spared(exc):  # the attempt's record
                    took = pin.looked_before + pin.lookup_seconds + pin.link_seconds
                    took += self.clock() - asked - exc.waited
                    self._record(pin.source, pin.answer, False, took)
                failures.append(f"{pin.source.name}: {exc}")
                (_step if isinstance(exc, _Refused) else _failed_step)(
                    f"{pin.source.name}: {exc} (lookup {pin.lookup_seconds:.1f}s, link"
                    f" {pin.link_seconds:.1f}s, then {self.clock() - asked:.1f}s)"
                )
                if not at_zero:
                    # (Held up at the add-on's limits, or its join goes on: its link is
                    # good - no new one is asked for, the request's time is over.)
                    if known is None or _kept(exc):
                        raise PinBroken(str(exc)) from None
                    if not new:  # the play's own link failed: its source gets a fresh one
                        pin = None
                        continue
                _done(pin.source, cut=capped and isinstance(exc, _TimedOut), slow=_unfinished(exc))
                tried.add(pin.source.id)
                pin = None

    def _routing_on(self, pin: Pin, since: float) -> Trace | None:
        """The routing that found ``pin``, when it is another request's - a client's, still
        going on: it will go on to its next source when the link fails; or one that
        ended without audio, since this request began, with an answer shared with requests
        that waited."""
        by = pin.by
        if by is None or by is _TRACE.get():
            return None
        if by.over.is_set():
            return by if by.shared is not None and by.ended_at >= since else None
        return by if by.capped else None

    def _borrowed(
        self, pin: Pin, exc: Exception, failures: list[str], asked: float, by: Trace
    ) -> Trace:
        """Another request's link failed here too: noted; the routing that found it counts
        it and goes on (this request does not forget its pin or count it)."""
        failures.append(f"{pin.source.name}: {exc}")
        _step(f"{pin.source.name}: {exc} (another request's link, then"
              f" {self.clock() - asked:.1f}s)")  # fmt: skip
        return by

    async def _after(
        self, owner: Trace, track: Track, until: float, tried: set[int], failed: Pin | None
    ) -> Pin | None:
        """Wait (until ``until``) for another request's routing whose link (``failed``)
        failed here: its next link as soon as it has one, or its answer when it ended
        without audio; None when it is still going on at ``until``, or ended without a link
        this request may use (it routes then)."""
        began = self.clock()
        while True:
            pin = self.pinned(track.song_id)
            if pin is not None and pin is not failed and pin.source.id not in tried:
                break
            pin = None
            if owner.over.is_set() or self.clock() >= until:
                break
            if len(self._published) > 4096:  # its waiters wake, look, and wait again
                for waited in self._published.values():
                    waited.set()
                self._published.clear()
            published = self._published.setdefault(track.song_id, anyio.Event())
            with anyio.move_on_after(max(0.0, until - self.clock())):
                await _either(owner.over, published)
        if self.clock() - began >= 0.5:
            _step(f"waited {self.clock() - began:.1f}s for the routing that found that link")
        if pin is not None:
            return pin
        if owner.over.is_set() and owner.shared is not None:
            if failed is not None:
                self.forget(track.song_id, failed)  # a link kept by mistake: not the song's
            _stop("the routing that found that link ended without audio (its answer is shared)")
            raise _Shared(owner.shared)
        return None

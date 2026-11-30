"""What each add-on did and is held to: its time in a play and alone, misses, other
recordings, errors, cooldowns, rate limits, sign-ins and timeouts; and failed routings -
why, and what they left to try for a routing that continues them.
"""

from __future__ import annotations

from shijhon.delivery import pacing
from shijhon.delivery.addon import NEEDS_SIGN_IN, SIGN_IN_SECONDS, AddonError
from shijhon.delivery.play_state import PlayState
from shijhon.delivery.plays import _ACCEPT, CUT_SECONDS, MAX_MISSES, Pin, Track, _left_out, log
from shijhon.delivery.ranges import ByteRange
from shijhon.delivery.signals import (
    NoSource,
    _Changed,
    _Cooling,
    _Error,
    _Failed,
    _Joining,
    _Paced,
    _paced,
    _Preparing,
    _Refused,
    _Shared,
    _SignIn,
    _TimedOut,
    _Unusable,
    _Wrong,
)
from shijhon.delivery.sources import Attempt, Source, usual_seconds
from shijhon.delivery.traces import _TRACE, Leftover, _step, _stop

# Add-on errors that count toward a source's cooldown: an HTTP 5xx or no connection
# (a connect timeout too) - "failed" - and a malformed answer ("broken"). Answers about one
# song (an unexpected status, no URL: "invalid") and slow answers do not (the primary's
# timeouts have a rule of their own).
_ERRORS = {"failed", "broken"}
ERROR_RUN_SECONDS = 600.0  # errors further apart than this are not one run


RESUME_SECONDS = 60.0  # a routing that ended without audio can be continued this long


class Outcomes(PlayState):
    def _routing_failed(
        self, track: Track, requested: ByteRange | None, purpose: str, exc: NoSource
    ) -> None:
        """A play's full routing (not one its own wait cap cut short) ended without audio:
        requests for the song that waited meanwhile get this answer at once. Recorded before
        anything else can run (the song's lock is free already)."""
        if isinstance(exc, _Shared) or _left_out() or _ACCEPT.get() is not None:
            # (A download's routing that left sources out is no answer for a play, nor one
            # that tested the audio by its own terms.)
            return
        trace = _TRACE.get()
        capped = trace is not None and trace.ended.startswith("the wait cap")
        if (requested is None or requested.at_zero) and purpose == "play" and not capped:
            for name in self._names(track.song_id):  # (one song under both its names)
                self._failed[name] = (self.clock(), list(exc.reasons))
            if trace is not None:  # for requests whose link from it failed
                trace.shared = list(exc.reasons)
            if len(self._failed) > 4096:
                self._failed.clear()

    def _left_over(self, song_id: str, left: Leftover) -> None:
        """A routing at byte zero ended without audio: what it left to try, kept a moment
        for a request that continues it. A routing that tried nothing (it shared
        another's failure, or had no source) leaves the one before in place."""
        if not left.planned:
            return
        left.at = self.clock()
        self._leftovers.pop(song_id, None)  # newest last: the oldest go first
        self._leftovers[song_id] = left
        if len(self._leftovers) > 4096:
            now = self.clock()
            for key in [k for k, v in self._leftovers.items() if now - v.at > RESUME_SECONDS]:
                del self._leftovers[key]
            while len(self._leftovers) > 4096:
                self._leftovers.pop(next(iter(self._leftovers)))

    def _sources_failed(self, track: Track, left: Leftover) -> None:
        """A routing at byte zero ended without audio: the sources it is done with - those
        that failed or lacked the song, not those it gave up on while they may still be
        preparing it (cut short by the wait cap, a primary switched away from) - are kept
        for a while, so that a client's retry goes to the others."""
        if self.settings.retry_skip_seconds <= 0:
            return
        now = self.clock()
        record = self._failed_at.pop(track.key, {})  # newest last: the oldest go first
        for source_id in left.slow | set(left.cut):
            record.pop(source_id, None)
        for source_id in left.done - left.slow:
            record[source_id] = now
        self._failed_at[track.key] = record
        while len(self._failed_at) > 4096:
            self._failed_at.pop(next(iter(self._failed_at)))

    async def _skip_failed(self, track: Track, tried: set[int]) -> None:
        """The sources that failed for this song (or lacked it) a moment ago are not tried
        again (``tried``) until the window has passed; logged once each."""
        recent = {s: ago for s, ago in self._recently_failed(track).items() if s not in tried}
        if not recent:
            return
        tried |= set(recent)
        skipped = [
            f"{s.name} {recent[s.id]:.0f}s ago"
            for s in await self.registry.streaming()
            if s.id in recent
        ]
        if skipped:
            _step(f"not asked again yet (failed for this song): {', '.join(skipped)}")

    def _recently_failed(self, track: Track) -> dict[int, float]:
        """The sources that failed for this song (or lacked it) within the retry window, and
        how long ago."""
        window = self.settings.retry_skip_seconds
        record = self._failed_at.get(track.key)
        if window <= 0 or not record:
            return {}
        now = self.clock()
        return {s: now - at for s, at in record.items() if now - at <= window}

    def _resumable(self, song_id: str) -> Leftover | None:
        left = self._leftovers.get(song_id)
        if left is None or self.clock() - left.at > RESUME_SECONDS:
            return None
        return left

    async def _first_done(self, left: Leftover) -> bool:
        """The routing ``left`` came from is done with the plan's first add-on (it failed or
        lacked the song; not cut short)."""
        for source in await self.registry.streaming():
            return source.id in left.done
        return False

    async def _left_plan(self, left: Leftover) -> tuple[list[Source], dict[int, str]]:
        """A continued routing's order: the sources the wait cap cut short while they were
        preparing the song (in the order they were cut short), then those that said they
        were preparing it - in the routing's order -, then those the routing did not try
        (in its order); never again those it is done with (they failed or lacked the song a
        moment ago)."""
        enabled = {s.id: s for s in await self.registry.streaming()}
        unordered = sorted(i for i in left.preparing if i not in left.order)
        preparing = unordered + [i for i in left.order if i in left.preparing]
        order = left.cut + preparing + left.order
        plan: list[Source] = []
        for source_id in order:
            source = enabled.get(source_id)
            if source is not None and source_id not in left.done and source not in plan:
                plan.append(source)
        return plan, dict(left.hints)

    def _shared_failure(self, song_id: str, since: float) -> None:
        """Another request's routing of this song failed while this one waited for it: the
        same answer, at once (repeating it would double the client's wait)."""
        failed = self._failed.get(song_id)
        if failed is not None and failed[0] >= since:
            _stop("a routing of this song failed a moment ago (its answer is shared)")
            raise _Shared(failed[1])

    def _seconds(self, source: Source) -> float:
        """The add-on's time when it is asked alone (a download, a song prepared ahead, a
        fetch ahead, a routing continued): its own, else the installation's."""
        return source.budget if source.budget is not None else self.settings.budget_seconds

    def _step_seconds(self, step: list[Source]) -> float:
        """A step's time in a play: when the next step's add-ons join, the longest of its
        add-ons' times (each its own, else the installation's), as the dashboard shows it."""
        fallback = self.settings.budget_seconds
        times = [s.step_seconds if s.step_seconds is not None else fallback for s in step]
        return max(times) if times else fallback

    def _slow_now(
        self, source: Source, trying: float, step_seconds: float, last: bool = False
    ) -> bool:
        """Whether an add-on stopped after ``trying`` seconds (its waits at its own limits
        left out), because another's audio came first, counts a timeout: past its step's
        time and ``slow_after`` times its usual time to first audio (with none known, past
        its step's time alone). The last step has no time of its own: there the default
        step time (``budget_seconds``) counts as its time."""
        if last:
            step_seconds = self.settings.budget_seconds
        if trying <= step_seconds:
            return False
        usual = usual_seconds(source.stats)
        if usual is None:
            return True
        factor = source.slow_after if source.slow_after is not None else self.settings.slow_after
        return trying > factor * usual

    async def _walk_seconds(self) -> float:
        """A request's time when it asks the add-ons one at a time: each one's own time
        (not those cooling down)."""
        sources = [s for s in await self.registry.streaming() if not self.registry.cooling(s.id)]
        return sum(self._seconds(s) for s in sources) or self.settings.budget_seconds

    def _record(self, source: Source, answer: str, delivered: bool, seconds: float) -> None:
        """One attempt at ``source`` at byte zero (Add-ons and Diagnostics show them); kept
        across restarts."""
        self.registry.attempted(source, Attempt(self.clock(), answer, delivered, max(0.0, seconds)))

    def _missed(self, source: Source, track: Track) -> None:
        """``source`` does not have this recording: remembered for a while, so that later
        requests do not ask it again."""
        if self.settings.miss_hours <= 0:
            return
        key = (source.id, _recording(track))
        self._misses.pop(key, None)  # newest last: the oldest go first
        self._misses[key] = self.clock() + self.settings.miss_hours * 3600
        if len(self._misses) > MAX_MISSES:
            now = self.clock()
            for old in [k for k, until in self._misses.items() if until <= now]:
                del self._misses[old]
            while len(self._misses) > MAX_MISSES:
                self._misses.pop(next(iter(self._misses)))

    def _lacks(self, source: Source, track: Track) -> bool:
        """``source`` said it does not have this recording (remembered)."""
        return self._misses.get((source.id, _recording(track)), 0.0) > self.clock()

    def _count_timeout(self, source: Source, exc: Exception) -> None:
        """A timeout of ``source`` toward its cooldown: not a wait at its limits, a DASH
        join's beyond its first, nor one that was preparing the song unless it waited until
        its time ran out."""
        again = isinstance(exc, _Joining) and exc.again
        at_once = isinstance(exc, _Preparing) and not exc.waited_out
        if isinstance(exc, _TimedOut) and not _paced(exc) and not again and not at_once:
            self._slow(source)

    def _slow(self, source: Source) -> None:
        """Count a timeout of ``source``; enough of them without a delivery in between cool
        it down. Until it delivers again, each further one cools it down again."""
        count = source.stats.timeouts_since_delivery + 1
        source.stats.timeouts_since_delivery = count
        if count >= max(1, self.settings.cooldown_timeouts):
            self.registry.cool_down(source.id, self.settings.cooldown_seconds)
            log.info(
                "source %s timed out %d times without delivering; cooling down for %gs",
                source.name,
                count,
                self.settings.cooldown_seconds,
            )

    def _known_wrong(self, source: Source, track: Track) -> bool:
        """``source`` delivered another recording of this one lately."""
        return self._wrong.get(_wrong_key(source, track), 0.0) > self.clock()

    def _link_failed(self, pin: Pin, exc: _Changed, unknown: bool) -> None:
        """A link the source just gave did not work: its failure (once per link). Not when it
        served another file than the play knew (``unknown`` False: a continuing play), which
        is normal at another source."""
        rejected = exc.status in (403, 410) or (exc.status == 412 and unknown)
        if rejected and not pin.failed and not pin.delivered:
            pin.failed = True
            self.registry.failed(pin.source, f"a new link answered {exc}")

    def _source_error(self, source: Source, exc: AddonError) -> None:
        """An add-on's answer that is an error: its failure, and - a rate limit - the time
        it is left alone for; errors count toward its cooldown. Not one it was not asked
        for ("cooling"), one that it is preparing the song ("preparing": no failure - not
        ready in time is counted where the attempt ends), nor another request's answer
        shared (counted there)."""
        if exc.kind in ("cooling", "preparing") or exc.shared:
            return
        if exc.kind == "sign_in":
            self._needs_sign_in(source, exc.url)
            return
        self.registry.failed(source, exc.reason)
        if exc.kind == "rate_limited":
            self._rate_limited(source, exc.retry_after)
        elif exc.kind in _ERRORS:
            self._errored(source, exc.reason)

    def _needs_sign_in(self, source: Source, url: str | None) -> None:
        """The add-on said its operator must sign in again: no failure of its own, nor an
        error toward its cooldown, but passed over for ``SIGN_IN_SECONDS`` (asked again after
        it: by then perhaps signed in) and shown as needing sign-in until it delivers audio
        again (or is changed, or turned off and on); logged when it is new."""
        if self.registry.needs(source.id, "sign_in", url, SIGN_IN_SECONDS):
            log.warning(
                "add-on %s needs its operator to sign in again%s; passed over for %d minutes"
                " at a time until it delivers again (or is asked again on the Add-ons page)",
                source.name,
                " (its page for it is on the Add-ons page)" if url else "",
                SIGN_IN_SECONDS // 60,
            )

    def _passed_over(self, source: Source) -> str:
        """Why the routing passes a source over now, for its steps."""
        signing_in = self.registry.passed_over_for_sign_in(source.id)
        return NEEDS_SIGN_IN if signing_in else "cooling down"

    def _failure(self, source: Source, exc: _Failed, pin: Pin | None = None) -> None:
        """A failed attempt at ``source`` (its link or its audio), in its diagnostics; an
        error counts toward its cooldown - once for a link (``pin``)."""
        if isinstance(exc, (_Wrong, _Unusable, _Paced, _Cooling, _Refused, _SignIn)):
            # Counted once, where it was found; a wait at its limits is not its failure, nor
            # audio a request refused by its own terms, nor a sign-in its operator owes.
            return
        self.registry.failed(source, str(exc))
        if isinstance(exc, _Error) and not (pin is not None and pin.errored):
            if pin is not None:
                pin.errored = True
            self._errored(source, str(exc))

    def _errored(self, source: Source, reason: str) -> None:
        """An error from the source - an HTTP 5xx, no answer, a broken answer; not a miss, a
        refusal or a slow answer. Enough of them in a row without a delivery in between cool
        it down, so that plays go to the other sources at once; until it delivers again,
        each further one cools it down again - briefly each time, so that it comes back
        quickly."""
        now = self.clock()
        if now - source.stats.last_error_at > ERROR_RUN_SECONDS:
            source.stats.errors_since_success = 0  # an old error: a new run
        source.stats.last_error_at = now
        source.stats.errors_since_success += 1
        count = source.stats.errors_since_success
        threshold = self.settings.cooldown_errors
        if threshold <= 0 or count < threshold or self.registry.cooling(source.id):
            return
        self.registry.cool_down(source.id, self.settings.cooldown_seconds)
        log.info(
            "source %s: %d errors in a row (the last: %s); passed over for %gs",
            source.name,
            count,
            reason,
            self.settings.cooldown_seconds,
        )

    def _rate_limited(
        self, source: Source, retry_after: float | None, *, audio: bool = False
    ) -> None:
        """The source answered "too many requests" (an API request, an availability check,
        its audio): no API request is sent to its origin for the time its ``Retry-After``
        named (``retry_after``: seconds, validated - ``pacing.retry_after``), else for the
        cooldown - and, when its audio said so (``audio``), no audio request either; a time
        under way is never shortened."""
        wanted = self.settings.cooldown_seconds if retry_after is None else retry_after
        seconds = self.registry.limited(source, wanted, audio=audio)
        log.info(
            "source %s rate limited (%s); not asked for %.0fs",
            source.name,
            "no Retry-After" if retry_after is None else f"Retry-After {retry_after:g}s",
            seconds,
        )

    def _timed_out(self, reason: str, waits: pacing.Waits, before: float = 0.0) -> _TimedOut:
        """A request's time ran out: the add-on's timeout - unless the time ran out while
        the request waited at the add-on's limits, or it had waited there for more than a
        moment (``before``: for its link too): then the add-on never had it (``_Paced``)."""
        held = waits.at or (pacing.REQUESTS if before + waits.seconds >= CUT_SECONDS else None)
        return _TimedOut(reason) if held is None else _Paced(held)


def _wrong_key(source: Source, track: Track) -> tuple[int, str]:
    """A source's other recording is remembered for the recording and its catalog length
    (one ISRC on two versions of different lengths stays two)."""
    return source.id, f"{_recording(track)}@{round(track.duration_ms / 10_000)}"


def _recording(track: Track) -> str:
    """A recording as the primary's misses remember it: its ISRC, else the track. A
    diagnostic play (``Track.own``) remembers under its own name only: what it found
    missing or wrong never keeps a listener's play from asking."""
    isrc = "".join(ch for ch in track.isrc or "" if ch.isalnum()).upper()
    return f"isrc:{isrc}" if isrc and track.own is None else f"track:{track.key}"

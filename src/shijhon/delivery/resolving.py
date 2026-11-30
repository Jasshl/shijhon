"""Resolving a song at the add-ons: its link at one source (looked up, prepared, renewed),
and a continuing play re-resolved to the same file.
"""

from __future__ import annotations

import anyio

from shijhon.catalog.model import ITEM_ID
from shijhon.delivery import pacing
from shijhon.delivery.addon import AddonError, of_catalog, own_track
from shijhon.delivery.outcomes import _ERRORS, Outcomes
from shijhon.delivery.plays import (
    _BULK_LEASE,
    _BULK_REUSE,
    CUT_SECONDS,
    Known,
    Pin,
    PlaybackSettings,
    Track,
    _earliest,
    _holds,
    _link,
    log,
)
from shijhon.delivery.signals import (
    NoSource,
    _Cooling,
    _Error,
    _Failed,
    _Limited,
    _Missing,
    _Paced,
    _Preparing,
    _Reacquire,
    _SignIn,
    _spared,
    _TimedOut,
    _unfinished,
)
from shijhon.delivery.sources import Source
from shijhon.delivery.traces import _TRACE, _done, _failed_step, _step, _stop

_GONE = ("unavailable", "expired")  # a track ID the add-on had before is no longer there


NOT_READY = "not ready within its budget"


class Resolving(Outcomes):
    async def _continuing(
        self, known: Known, tried: set[int]
    ) -> tuple[list[Source], dict[int, str]]:
        """A continuing play's order: the source it started from (with its track ID), then
        the others; each must deliver the same representation. Without a size or an ETag to
        recognize it by, only the source it started from."""
        enabled = await self.registry.streaming()
        order = [s for s in enabled if s.id == known.source_id]
        if known.size is not None or known.etag is not None:
            order += [s for s in enabled if s.id != known.source_id]
        return [s for s in order if s.id not in tried], {known.source_id: known.track_id}

    async def _resolve(
        self,
        track: Track,
        deadline: float,
        tried: set[int],
        reasons: list[str],
        *,
        plan: tuple[list[Source], dict[int, str]] | None = None,
        cap: float | None = None,
        since: float | None = None,
        own: int | None = None,
        holding: Known | None = None,
        foreign: list[Pin] | None = None,
    ) -> Pin:
        """``holding``: a continuing play's file - the song's link is used only when it
        links that file (another request may have replaced it with another file meanwhile:
        the play looks for its own, never switching files); ``foreign``: links the
        request found to be other files."""
        # Concurrent first requests for a track share one resolution.
        async with self._routing_lock(track.song_id):
            pin = self.pinned(track.song_id)
            mine = pin is not None and all(pin is not other for other in foreign or ())
            if pin is not None and pin.source.id not in tried and mine and _holds(pin, holding):
                return pin
            if since is not None and not tried:
                self._shared_failure(track.song_id, since)
            return await self._resolve_held(
                track, deadline, tried, reasons, plan=plan, cap=cap, own=own
            )

    async def _resolve_held(
        self,
        track: Track,
        deadline: float,
        tried: set[int],
        reasons: list[str],
        *,
        plan: tuple[list[Source], dict[int, str]] | None = None,
        cap: float | None = None,
        own: int | None = None,
    ) -> Pin:
        """``_resolve`` for a caller that holds the track's resolution lock: the add-ons one
        at a time, in the plan's order (``plan``: another order, with add-on track IDs
        known), each within its step's time and ``deadline``. ``cap``: when a waiting
        client's first byte must have arrived, whatever the steps' times."""
        enabled = [s for s in await self.registry.streaming() if s.id not in tried]
        # A continuing play's own source (``own``) is asked while it cools down too:
        # only it has the play's file.
        candidates = [s for s in enabled if s.id == own or not self.registry.cooling(s.id)]
        trace = _TRACE.get()
        for source in enabled:
            if source not in candidates:
                note = f"{source.name}: {self._passed_over(source)}"
                if trace is not None and note not in trace.steps:
                    trace.add(note)
        hints: dict[int, str] = {}
        if plan is not None:
            # The current source objects: the configuration may have changed meanwhile.
            current = {s.id: s for s in candidates}
            candidates, hints = [current[s.id] for s in plan[0] if s.id in current], plan[1]
        if trace is not None and not trace.left.planned:  # the plan, for a routing continuing it
            trace.left.planned = True
            trace.left.order = [s.id for s in candidates]
            trace.left.hints.update(hints)
        missing = failed = timeless = 0
        for source in candidates:
            if source.id != own and self._lacks(source, track):
                missing += 1
                _done(source)
                tried.add(source.id)
                reasons.append(f"{source.name}: did not have it (remembered)")
                _step(f"{source.name}: did not have it (remembered)")
                continue
            if cap is not None and cap <= self.clock():
                reasons.append(f"{source.name}: the wait ran out")
                _stop("the wait cap was reached")
                break
            remaining = deadline - self.clock()
            if remaining <= 0:
                reasons.append(f"{source.name}: time budget used up")
                _step(f"{source.name}: no time left")
                timeless += 1
                continue
            limit = min(self._seconds(source), remaining)
            if cap is None:
                # Nobody waits (warm-ahead): an add-on still preparing the song gets an equal
                # share of the routing's longer time, if that is more than its step's.
                left = len(candidates) - candidates.index(source)
                limit = max(limit, remaining / left)
            # The wait cap ends it, taking more than a moment of its step's time: cut short.
            capped = cap is not None and self._seconds(source) - (cap - self.clock()) > CUT_SECONDS
            if cap is not None:
                limit = max(0.01, min(limit, cap - self.clock()))
            started = self.clock()
            try:
                pin = await self._resolve_at(source, track, limit, hints.get(source.id), cap=cap)
            except _Missing as exc:
                missing += 1
                self._record(source, "-", False, self.clock() - started - exc.waited)
                _done(source)
                tried.add(source.id)  # not asked again by a later pass
                reasons.append(f"{source.name}: {exc}")
                _step(f"{source.name}: {exc} {self.clock() - started:.1f}s")
                if exc.absent:
                    self._missed(source, track)
                continue
            except _Failed as exc:
                failed += 1
                if not _spared(exc):
                    self._record(source, "-", False, self.clock() - started - exc.waited)
                _done(source, cut=capped and isinstance(exc, _TimedOut), slow=_unfinished(exc),
                      preparing=isinstance(exc, _Preparing))  # fmt: skip
                tried.add(source.id)  # not asked again by a later pass
                reasons.append(f"{source.name}: {exc}")
                if cap is not None:  # (a timeout nobody waited for is no reason to cool it)
                    self._count_timeout(source, exc)
                _failed_step(f"{source.name}: {exc} {self.clock() - started:.1f}s")
                continue
            pin.by = _TRACE.get()
            self._remember(track.song_id, pin)
            return pin
        failed += trace.failed if trace is not None else 0
        if not candidates:
            _stop("no source to try")
        elif failed == 0 and missing == 0 and timeless:
            _stop("the time was used up")
        elif failed == 0 and missing:
            rejected = any("a match was rejected" in r for r in reasons)
            _stop("no source had it" + (" (a match was rejected)" if rejected else ""))
        else:
            _stop("no source delivered")
        raise NoSource(reasons)

    async def _resolve_at(
        self,
        source: Source,
        track: Track,
        limit: float,
        hint: str | None = None,
        *,
        cap: float | None = None,
        looked: anyio.Event | None = None,
        before: float = 0.0,
        until: float | None = None,
    ) -> Pin:
        """Resolve ``track`` at one source within ``limit`` seconds. Raises ``_Missing``
        when the source does not have it and ``_Failed`` when the attempt failed (recorded
        in the source's diagnostics, except for an unsupported stream type). ``looked`` is
        set once its lookup has answered. ``before``: the seconds its lookup meanwhile took
        (its own budget counts from then). ``until``: when its first byte must come (an
        add-on in a play's race: the client's wait), instead of its own time. What the
        attempt waited at the add-on's request limit is noted with its outcome
        (``Pin.waited``, the exception's ``waited``)."""
        capacity = _BULK_LEASE.get()
        if _BULK_REUSE.get() or (
            capacity is not None and (not capacity.active or capacity.owner is not None)
        ):
            # Existing DASH admission covers joining its job, never a new preparation
            # or a replacement link which might open an independent transfer.
            raise _Reacquire("a replacement link needs its own upstream admission", resolve=True)
        with pacing.watched() as waits:
            try:
                pin = await self._resolved_at(
                    source, track, limit, hint, waits, cap=cap, looked=looked, before=before,
                    until=until,
                )  # fmt: skip
            except (_Missing, _Failed) as exc:
                exc.waited = waits.seconds
                raise
        pin.waited = waits.seconds
        return pin

    async def _resolved_at(
        self,
        source: Source,
        track: Track,
        limit: float,
        hint: str | None,
        waits: pacing.Waits,
        *,
        cap: float | None,
        looked: anyio.Event | None,
        before: float,
        until: float | None = None,
    ) -> Pin:
        if self._known_wrong(source, track):
            raise _Missing("another recording (remembered)")
        started = self.clock()
        notes: list[str] = []
        looked_up = started
        lacks = False  # an add-on for its catalog only: no audio to look up
        preparing: list[float] = []  # the waits for the add-on preparing the song
        try:
            with anyio.fail_after(limit):
                try:
                    lacks = "stream" not in (await source.addon.manifest()).resources
                    # A song of this add-on's own catalog carries the add-on's track
                    # ID: asked for by it, without a lookup.
                    own = None if hint or lacks else await _own_id(source, track, self.settings)
                    known = None if lacks else hint or own
                    track_id = (
                        None if lacks else known or await source.addon.find(track.wanted, notes)
                    )
                finally:
                    if looked is not None:
                        looked.set()
                looked_up = self.clock()
                try:
                    info = None if track_id is None else await _link(source, track_id, preparing)
                except AddonError as exc:
                    # (Its catalog's ID may be refused in other words than "not found".)
                    gone = ("unavailable", "expired", "invalid") if own else _GONE
                    if not known or exc.kind not in gone:
                        raise
                    # The ID it had before (or reported, or gave in its catalog) is gone:
                    # look the recording up.
                    track_id = await source.addon.find(track.wanted, notes)
                    if own and track_id == own:
                        raise  # (its catalog's ID again: asked for once, not twice)
                    info = None if track_id is None else await _link(source, track_id, preparing)
        except AddonError as exc:
            self._source_error(source, exc)
            if exc.kind == "sign_in":  # passed over for a while (``_source_error``)
                raise _SignIn(exc.reason) from None
            if exc.kind == "unavailable":  # a refusal, or a resource it lacks: not "absent"
                raise _Missing(exc.reason) from None
            if exc.kind == "cooling":  # not asked (a rate limit's time has not passed)
                raise _Cooling(exc.reason) from None
            if exc.kind == "rate_limited":
                raise _Limited(exc.reason) from None
            if exc.kind == "timeout" and not exc.shared:  # slow, as audio's is (not one
                raise _TimedOut(exc.reason) from None  # shared: another request's)
            if exc.kind == "preparing":  # not ready yet, and not within the time left
                # Waited for it (asked again): its time is used up but for less than the next
                # wait. Never waited (the first answer named more than was left): on at once.
                waited_out = bool(preparing)
                if waited_out:
                    self.registry.failed(source, NOT_READY)
                why = _not_ready(preparing, exc.retry_after)
                raise _Preparing(why, waited_out=waited_out) from None
            raise (_Error if exc.kind in _ERRORS else _Failed)(exc.reason) from None
        except TimeoutError:
            # Its time ran out in the queue, or what the queue left of it: not the add-on's
            # doing (it never had the time).
            if (held := waits.held(CUT_SECONDS)) is not None:
                raise _Paced(held) from None
            if preparing:  # ... asked again while it prepares the song, until the end
                self.registry.failed(source, NOT_READY)
                raise _Preparing(_not_ready(preparing), waited_out=True) from None
            self.registry.failed(source, "timeout")
            raise _TimedOut("timeout") from None
        except Exception as exc:  # a broken add-on must not break playback
            reason = f"unexpected {type(exc).__name__}"
            log.warning("source %s failed: %s", source.name, reason)
            self._failure(source, _Error(reason))
            raise _Error(reason) from None
        if lacks:
            raise _Missing("add-on does not stream")
        if track_id is None or info is None:
            # Absent only when its lookup said so (a source that cannot look it up - no
            # ISRC lookup for a track without one, no /resolve, no search - lacks nothing).
            absent = track_id is None and await _looks_up(source, track)
            raise _Missing(f"not available ({notes[0]})" if notes else "not available",
                           absent=absent)  # fmt: skip
        if info.joined and (off := self.joined_off(info.transport)) is not None:
            raise _Failed(f"{info.transport.upper()} is off ({off})")
        if waits.seconds >= 0.5:
            _step(f"{source.name}: waited {waits.seconds:.1f}s for its request limit")
        # A link is not yet a success: the source's first byte of audio is (``_request``).
        pin = Pin(track.song_id, source, track_id, info, self.clock())
        pin.seconds = track.duration_ms / 1000
        pin.lookup_seconds, pin.link_seconds = looked_up - started, self.clock() - looked_up
        # Its own time, from its lookup meanwhile (``before``), if any - or, with nobody
        # waiting (warm-ahead), the longer time its attempt was given; in a play's race,
        # until the client's wait (``until``).
        span = self._seconds(source) if cap is not None else max(self._seconds(source), limit)
        pin.own_by = until if until is not None else started - before + span
        pin.first_byte_by = _earliest(pin.own_by, cap)
        return pin

    async def _prepare(self, declined: list[Source], track: Track) -> None:
        """Ask the first source that said "not now" to prepare the recording for next time
        - the first that does not ask not to be used for downloads (preparing is fetching
        the song for later): in the background, after everything a listener waits for,
        within a budget's time. (Its answer "too many requests" leaves the add-on alone like
        any other: the client sees to it.)"""
        with pacing.urgent(pacing.WARM), anyio.move_on_after(self.settings.budget_seconds):
            for source in declined:
                try:
                    if not (await source.addon.manifest()).downloads:
                        continue
                    await source.addon.availability(track.wanted, prepare=True)
                except AddonError as exc:
                    self._source_error(source, exc)
                return


async def _own_id(source: Source, track: Track, settings: PlaybackSettings) -> str | None:
    """The source's own track ID: by its key, or its confirmed catalog identity.

    A declared identity is trusted only at the configured catalog add-on, while its
    current manifest still matches the operator's confirmation.
    """
    ref = track.ref or track.own
    if of_catalog(source.key, ref):
        return own_track(source.key, (await source.addon.manifest()).id, ref)
    if source.name != settings.catalog_addon or not settings.catalog_identity:
        return None
    manifest = await source.addon.manifest()
    declared = manifest.full_catalog
    key, _, item = (ref or "").partition(":")
    if (
        declared is not None
        and declared.key
        and declared.identity == settings.catalog_identity
        and key == declared.key
    ):
        return item if ITEM_ID.fullmatch(item) and item not in (".", "..") else None
    return None


def _not_ready(preparing: list[float], ready_in: float | None = None) -> str:
    """Why: "not ready within its budget (preparing, ready in 5s, asked again 2 times)"."""
    asked = len(preparing)
    told = f", ready in {ready_in:g}s" if ready_in is not None else ""
    again = f", asked again {asked} time{'s' if asked != 1 else ''}" if asked else ""
    return f"{NOT_READY} (preparing{told}{again})"


async def _looks_up(source: Source, track: Track) -> bool:
    """Whether the source can look the recording up (its answer "not found" means it lacks
    it): by ISRC, when the track has one, or by ``/resolve`` or its search."""
    try:
        resources = (await source.addon.manifest()).resources
    except Exception:
        return False
    return ("isrc" in resources and bool(track.isrc)) or bool({"resolve", "search"} & resources)

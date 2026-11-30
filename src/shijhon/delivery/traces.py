"""The records of routings: a routing's trace (its steps, why it ended, what it left to
try) for the log line of a play without audio, and the latest routings kept for the
dashboard's Diagnostics - each play's with what happened later in it (``PlayTrace``: its
resumes and seeks, as the interceptor answered them; in memory only, bounded).
"""

from __future__ import annotations

import contextlib
import secrets
from collections import deque
from collections.abc import Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field

import anyio

from shijhon.delivery.sources import Source


@dataclass
class Leftover:
    """What a routing that ended without audio left to try: its order, the add-on track IDs
    known, the sources done with (they failed or lacked the song) and those the client's
    wait cap cut short while they were still preparing the song."""

    at: float = 0.0
    order: list[int] = field(default_factory=list)
    hints: dict[int, str] = field(default_factory=dict)
    done: set[int] = field(default_factory=set)
    cut: list[int] = field(default_factory=list)  # in the order they were cut short
    planned: bool = False  # it got as far as its plan (else nothing to continue)
    # Of ``done``, those given up on while they may still have been preparing the song
    # (stopped for another add-on's audio, or for one that has the song ready): no failure
    # for a client's retry.
    slow: set[int] = field(default_factory=set)
    # Those that said they were preparing the song when their time ran out: not done with -
    # a routing that continues this one asks them again (after those cut short).
    preparing: set[int] = field(default_factory=set)


@dataclass
class Trace:
    """What one routing did - each step with its source and time - for the log line of a
    play that ends without audio (and of one a fallback served); and what it left to try,
    for a routing that continues it."""

    started: float
    steps: list[str] = field(default_factory=list)
    ended: str = ""  # why the routing stopped without audio
    failed: int = 0  # sources that failed (not merely lacked the track)
    left: Leftover = field(default_factory=Leftover)
    # Set when the routing is over. A request that used a link it found, which failed, waits
    # for it - for a client's routing (``capped``: bounded by a client's wait cap) -
    # and gets its answer when it is one shared with requests that waited (``shared``: a
    # play's full routing that ended without audio).
    over: anyio.Event = field(default_factory=anyio.Event)
    ended_at: float = 0.0  # when it was over
    capped: bool = False
    shared: list[str] | None = None

    def add(self, text: str) -> None:
        if len(self.steps) < 40:
            self.steps.append(text)

    def stop(self, why: str) -> None:
        if not self.ended:
            self.ended = why


@dataclass
class Departure:
    """When the waiting client left before its answer (set by the request's handler, on the
    deliverer's clock)."""

    at: float | None = None


@dataclass
class Routing:
    """One routing at byte zero, for the dashboard's Diagnostics: when (wall clock), the
    song, what it was for, the add-on that served it (empty: none), how long its first
    byte took, and its steps."""

    at: float
    title: str
    artist: str
    purpose: str
    served: str
    seconds: float
    steps: tuple[str, ...]
    ended: str = ""  # why it ended without audio
    # The add-ons had no audio for it (why: ``ended``), so the song's own file in the
    # library played: a song whose file is below the listener's minimum (``file_plays``).
    file: bool = False
    # What happened later in the play it began: set once its first answer's first bytes
    # were sent to a listener's play (``Interceptor``), then filled as its later requests
    # come; None: no play followed.
    play: PlayTrace | None = field(default=None, compare=False)


_TRACE: ContextVar[Trace | None] = ContextVar("shijhon_routing_trace", default=None)
# Set while a song whose own file plays when the add-ons have no audio for it is routed
# (``file_plays``).
_FILE_PLAYS: ContextVar[bool] = ContextVar("shijhon_file_plays", default=False)


@contextlib.contextmanager
def file_plays() -> Iterator[None]:
    """Around the routing of a song whose own file in the library plays when the add-ons
    have no audio for it (its file is below the listener's minimum): a routing that ends
    without audio is noted for Diagnostics as played from its file, not as no audio."""
    token = _FILE_PLAYS.set(True)
    try:
        yield
    finally:
        _FILE_PLAYS.reset(token)


def _step(text: str) -> None:
    trace = _TRACE.get()
    if trace is not None:
        trace.add(text)


def _stop(why: str) -> None:
    trace = _TRACE.get()
    if trace is not None:
        trace.stop(why)


def _done(
    source: Source, *, cut: bool = False, slow: bool = False, preparing: bool = False
) -> None:
    """The routing is done with ``source`` (it failed or lacked the song); ``cut``: the
    client's wait cap ended its attempt while it was still preparing the song; ``slow``:
    given up on for another source while it may still have been preparing it;
    ``preparing``: it said it was preparing the song (``_Preparing``) - not done with."""
    trace = _TRACE.get()
    if trace is not None:
        if cut:
            if source.id not in trace.left.cut:
                trace.left.cut.append(source.id)
        elif preparing:
            trace.left.preparing.add(source.id)
        else:
            trace.left.done.add(source.id)
            if slow:
                trace.left.slow.add(source.id)


def _failed_step(text: str) -> None:
    """A step at which a source failed (an error, a timeout), not merely lacked the track."""
    trace = _TRACE.get()
    if trace is not None:
        trace.failed += 1
        trace.add(text)


# A play followed past its first byte, for Diagnostics' Recent starts: its later requests
# kept (the newest so many) and how each answer ended. In memory only.
PLAY_REQUESTS = 24


@dataclass
class Later:
    """One later request of a play - a resume, a seek, its start asked again - as Shijhon
    answered it: when (wall clock), the range asked for (``ranged``: "bytes" with its
    ``first`` and ``last`` byte - ``first`` None: the file's last ``last`` bytes -, "none"
    or "unreadable"), what it was (a resume is inferred: its range begins where the bytes
    sent last stopped), where its answer came from (``held``: the copy Shijhon holds;
    ``link``: the add-on's link; ``renewed``: a new link from the add-on; ``navidrome``:
    the library's copy; empty: no audio, ``failed`` says why), the add-on, the answer's
    status and the seconds to its first byte of audio (None: it sent none); once its
    answer ended, the bytes sent and how it ended (``ending``)."""

    at: float
    ranged: str
    first: int | None
    last: int | None
    what: str
    answered: str
    source: str = ""
    status: int = 0
    seconds: float | None = None
    final: bool = False  # in final form (the song's library file), not the add-on's as is
    failed: str = ""
    sent: int | None = None
    ending: str = ""


@dataclass(eq=False)
class PlayTrace:
    """What happened later in a play whose start is in Recent starts, by an opaque ID of
    its own: how its first answer ended, and its later requests (``Later``). Only what the
    server sent - never what the player decoded."""

    id: str
    final: bool = False  # its first answer was in final form
    sent: int | None = None  # its first answer's bytes, once it ended
    ending: str = ""
    later: deque[Later] = field(default_factory=lambda: deque(maxlen=PLAY_REQUESTS))
    more: int = 0  # later requests no longer kept (beyond ``PLAY_REQUESTS``)
    # The byte after the last one its latest answer sent: a range from there is a resume.
    next: int | None = None

    @classmethod
    def new(cls) -> PlayTrace:
        return cls(secrets.token_hex(4))

    def add(self, later: Later) -> Later:
        if len(self.later) == self.later.maxlen:
            self.more += 1
        self.later.append(later)
        return later

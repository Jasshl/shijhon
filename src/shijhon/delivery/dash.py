"""DASH links of add-ons: served at once as the song's library file, or joined into it
first - and HLS links, always joined first.

**At once** (``Dash.served``, ``[delivery] dash_start = "at_once"``): the manifest, its
init segment (refused when its boxes say the audio is encrypted), then each media
segment's first bytes, a few at once - its size, its ETag and its ``moof`` (``_scanned``;
of byte ranges of one file, in one multi-range request: ``_gathered``). The file is the
segments' audio as a native file (``delivery.native``: FLAC, MP3, or a fast-start M4A),
the placeholder's tags written in - one file for each set of tags, made of what was
planned - and is served from then on, a range waiting only for the segments it covers;
the rest is fetched in the background into the kept file, which is the very bytes served
and goes into the library as it is. A segment is checked as it comes: its
size and ETag those its scan told, its ``moof`` the one its first bytes told
(``native.check``). Audio a native file is not written of - segments of several movie
fragments, byte ranges whose server answers no multi-range request (remembered for its
origin), an init segment ``native`` refuses - is served as before: one MP4 file of the
init segment, an index of the segments and the segments (``delivery.segmented``), each
segment's size from one byte of it. A manifest whose segments cannot be indexed (one
file, no durations) or a segment that tells no size is joined as below instead.

**A join** (``Dash.joined``; ``dash_start = "complete"``, the fallback above, and every
copy for the library), one at a time for an add-on's track and the quality asked for,
which every request for it waits for:

1. the manifest, at most 1 MiB (``delivery.mpd`` reads it);
2. its init segment - refused when its boxes say the audio is encrypted;
3. its segments, a few at once, written in order into one fragmented MP4 (a whole file as
   it comes); a segment that fails with an HTTP 5xx or a broken connection is asked for
   once more;
4. the segments' audio written as a native file (``delivery.native``), as a file served
   at once is - the same segments and tags give the same bytes and entity tag; audio a
   native file is not written of (and an HLS playlist's) is copied by ffmpeg instead, a
   separate process reading only that local file, without re-encoding it, into a native
   FLAC, an MP3 or a fast-start M4A (AAC, ALAC);
5. the result is checked - audio, of the catalog's length - and kept.

An HLS playlist (``delivery.hls``: told by its first bytes, whatever the link said) is
joined the same way: a master playlist's chosen media playlist is read too, then its
initialization section and segments are fetched as a manifest's are - AES-128 segments
decrypted with their keys, asked for as segments are, packed audio's ID3 timestamps taken
off - into one file of fragmented MP4, MPEG-TS, ADTS or MP3, which ffprobe reads for its
codec and ffmpeg copies out (also into an Ogg Opus). A media playlist offers no choice:
its joined audio's bitrate must be in the quality range.

Every request of it is an audio request of the add-on's, as a direct link's is: through
the add-on's client (each host and each redirect checked by the network policy) and its
limits (each one an audio opening). Headers the add-on gave with its link go only to the
link's own origin, not on through a redirect to another.

A join - and the fetching of a file served at once - is background work: it goes on when
the request that started it ends (its time ran out, the client left, a fallback was
taken), for up to the client's wait cap from its start, or longer while a request waiting
for it still has time - so that the app's retry, or the next request for the song, gets
its file at once or waits for the same join. It is as urgent at the add-on's limits as
the most urgent request waiting for it (the song being played first); with none waiting,
it is Shijhon's own background work. Only a few run at once, for everyone together,
besides the songs being played: the others wait their turn, the most urgent first. A stop
ends them all: a join leaves nothing half-joined, and a file served at once stays until the
next start empties the folder.

Joined files and files served at once are kept in a folder of their own, the least
recently used going first past its size - never one being read or fetched, never the
newest. None outlives a restart.
"""

from __future__ import annotations

import contextlib
import hashlib
import itertools
import logging
import re
import shutil
import subprocess
import time
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterator, Mapping
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Any, Protocol, TypeVar

import anyio
import anyio.to_thread
import httpx
import mutagen
from anyio import AsyncFile
from mutagen.flac import FLAC
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4
from mutagen.oggopus import OggOpus

from shijhon.delivery import finalform, hls, mpd, native, pacing, segmented
from shijhon.delivery.addon import NEEDS_SIGN_IN, sign_in_needed
from shijhon.delivery.netpolicy import USER_AGENT, denied
from shijhon.delivery.pacing import AddonPace
from shijhon.delivery.segmented import Probe, Served
from shijhon.locks import KeyedLocks

log = logging.getLogger(__name__)

MAX_FILE_BYTES = 1024 * 1024 * 1024  # a joined file, as a download-first file, at most
MAX_SEGMENT_BYTES = 16 * 1024 * 1024  # one segment (held in memory until its turn)
MAX_INIT_BYTES = 1024 * 1024  # an init segment (a few kilobytes as muxers write them)
FRESH_SECONDS = 5.0  # a file just joined is not pushed out before its waiters take it
REMUX_SECONDS = 30.0
JOINS_AT_ONCE = 3  # for everyone together ([delivery] dash_joins_at_once)
PROBES_AT_ONCE = 8  # segments' sizes asked for at once (each an audio opening), at most
MAX_PROBE_BYTES = 64  # a probe's answer (one byte asked for)
# A native file's scan (``native.Scan``): the first bytes of the first segments as much as
# ``native.PREFIX``, then of the others twice the most that one of those needed, rounded up
# to a power of two (``_learned``) - a segment's ``moof`` is short, and its last one longer.
LEARNED_AFTER = 8
MAX_SCAN_BYTES = 64 * 1024
# A manifest whose segments are byte ranges of one file: their first bytes asked for in one
# request (``multipart/byteranges``), so many ranges in each at most. A server that answers
# no such request keeps today's MP4 for its files, remembered per origin for a while.
RANGES_AT_ONCE = 128
RANGE_ORIGINS = 1024
WHOLE_KEYS = 4096  # tracks remembered as not to be served at once ...
WHOLE_SECONDS = 3600.0  # ... for this long
TURN = "waiting for a turn among the DASH joins"
_MOMENT = 1.0  # a wait at the add-on's limits longer than this: the add-on lacked the time
_OURS = re.compile(
    r"\.[0-9a-f]{32}\.(part|flac|m4a|mp3|opus)|[0-9a-f]{24}-[0-9a-f]{32}\.(flac|m4a|mp3|mp4|opus)"
)
_STRONG = re.compile(r'"[\x21\x23-\x7e]{1,200}"')
_PROBED = re.compile(r"bytes 0-0/(\d{1,15})")
_RANGED = re.compile(r"bytes (\d{1,15})-(\d{1,15})/(\d{1,15})")
_BOUNDARY = re.compile(r'boundary="?([0-9A-Za-z\'()+_,./:=?-]{1,70})"?')
_T = TypeVar("_T")
# What a request's file served at once is to carry: the placeholder's tags (None: none) and,
# for a play that began with one, a FLAC file's padding - asked once the representation is
# planned (``Dash.served``).
Wanted = Callable[[], Awaitable[tuple["finalform.Recipe | None", "int | None"]]]
# What a joined file of each kind of audio is written as: its suffix, its content type,
# ffmpeg's output options. ("mp4": any other audio an MP4 carries, from a fragmented file
# an add-on's link gave - ``copy_out``; never a DASH representation's. "opus", "ac3",
# "eac3": an HLS playlist's, in Ogg and in MP4.)
_OUTPUTS = {
    "flac": (".flac", "audio/flac", ["-f", "flac"]),
    "mp3": (".mp3", "audio/mpeg", ["-f", "mp3"]),
    "aac": (".m4a", "audio/mp4", ["-movflags", "+faststart", "-f", "mp4"]),
    "alac": (".m4a", "audio/mp4", ["-movflags", "+faststart", "-f", "mp4"]),
    "mp4": (".m4a", "audio/mp4", ["-movflags", "+faststart", "-f", "mp4"]),
    "opus": (".opus", "audio/ogg", ["-f", "opus"]),
    "ac3": (".m4a", "audio/mp4", ["-movflags", "+faststart", "-f", "mp4"]),
    "eac3": (".m4a", "audio/mp4", ["-movflags", "+faststart", "-f", "mp4"]),
}
# The audio of a joined HLS playlist as ffprobe names its codec: what it is copied out as.
_PROBED_KINDS = {
    "aac": "aac", "mp3": "mp3", "flac": "flac", "alac": "alac", "opus": "opus", "ac3": "ac3",
    "eac3": "eac3",
}  # fmt: skip
PROBE_SECONDS = 10.0


def ffmpeg_path() -> str | None:
    """ffmpeg on the PATH (DASH and HLS links are not played without it)."""
    return shutil.which("ffmpeg")


def ffprobe_path(ffmpeg: str) -> str | None:
    """ffprobe beside ``ffmpeg`` (as every ffmpeg package installs it), else on the PATH:
    what tells the codec of a joined HLS playlist."""
    beside = Path(ffmpeg).with_name("ffprobe")
    if Path(ffmpeg).is_absolute() and beside.is_file():
        return str(beside)
    return shutil.which("ffprobe")


class DashError(Exception):
    """A join that ended without a file. ``kind``: unsupported (a manifest or audio Shijhon
    does not play) | range (no quality in the range chosen) | short (``seconds`` long: a
    preview) | expired (``status``: 403, 410, 412) | rate_limited | cooling (not asked: rate
    limited a while ago) | denied (the network policy) | error (an HTTP 5xx, a broken
    connection or answer, a remux that failed) | failed (another answer) | timeout | paced
    (its time ran out at the add-on's limits) | changed (a segment is not the one its probe
    told: another file) | whole (not to be served at once: joined instead) | capacity
    (a reused admission cannot start a different job) | sign_in (the add-on said its
    operator must sign in again: ``needs_sign_in``, with the page where they do as ``url``
    when it named one). The reason names no address."""

    def __init__(
        self,
        kind: str,
        reason: str,
        *,
        status: int | None = None,
        seconds: float | None = None,
        url: str | None = None,
    ) -> None:
        super().__init__(reason)
        self.kind = kind
        self.status = status
        self.seconds = seconds
        self.url = url
        self.counted = False  # (the deliverer's: counted as the add-on's failure once)


class _Broken(Exception):
    """An HTTP 5xx, or a connection that broke: the part is asked for once more."""


class CapacityLease(Protocol):
    active: bool
    owner: object | None

    def retain(self) -> Callable[[], None]: ...

    def prepared(self) -> None: ...

    def network_done(self) -> None: ...


@dataclass(frozen=True)
class Link:
    """An add-on's DASH link, as a join needs it. ``key``: the add-on's track (and the
    quality asked for) - the same for every link the add-on gives for it."""

    key: str
    url: str = field(repr=False)
    headers: Mapping[str, str] = field(repr=False)
    http: httpx.AsyncClient = field(repr=False)
    pace: AddonPace | None = field(repr=False)
    name: str  # the add-on's, for the log
    lease: CapacityLease | None = field(default=None, repr=False, compare=False)
    reuse_only: bool = False  # this admission belongs to an existing job, never a new one
    # Told when one of the link's requests says the add-on's operator must sign in again
    # (with the page it named) - also a segment's in a fill after the audio began, whose
    # failure reaches no request for the song.
    signed_out: Callable[[str | None], None] | None = field(default=None, repr=False, compare=False)


@dataclass(eq=False)
class Joined:
    """A joined file, kept."""

    path: Path
    size: int
    etag: str  # strong, of its bytes
    content_type: str
    seconds: float
    kept_at: float = 0.0  # on the joiner's clock
    readers: int = 0
    gone: bool = False  # no longer kept: removed once its last reader is done
    used: int = 0  # when it was last used (the order of uses, files served at once too)
    # A file in final form (``delivery/finalform.py``: a placeholder's tags and the reserve
    # written in before its size and tag were told): what the keep is told of it. None:
    # its audio as it was copied out.
    form: finalform.Prepared | None = None


class _Wanted(pacing.Urgency):
    """A join's urgency at the add-on's limits and among the joins: that of the most urgent
    request waiting for it (a play that waits for a warm-ahead's join makes it a play's);
    with none waiting, Shijhon's own background work."""

    def __init__(self) -> None:
        self.waiting: list[pacing.Urgency] = []
        super().__init__(pacing.WARM)

    @property
    def level(self) -> int:
        return min((urgency.level for urgency in self.waiting), default=self._alone)

    @level.setter
    def level(self, value: int) -> None:
        self._alone = value

    @contextlib.contextmanager
    def wanted(self, urgency: pacing.Urgency) -> Iterator[None]:
        """A request waits for the join meanwhile (its urgency raised meanwhile - a
        warm-ahead's song reported as playing - is the join's at once)."""
        self.waiting.append(urgency)
        urgency.followers.append(self)
        self.changed()
        try:
            yield
        finally:
            urgency.followers.remove(self)
            self.waiting.remove(urgency)
            self.changed()


@dataclass(eq=False)
class _Job:
    # Its time (on anyio's clock): the wait cap from its start, or until the latest
    # deadline of the requests waiting for it when that is later.
    scope: anyio.CancelScope
    began: float = 0.0
    urgency: _Wanted = field(default_factory=_Wanted)
    waits: pacing.Waits = field(default_factory=pacing.Waits)
    done: anyio.Event = field(default_factory=anyio.Event)
    planned: anyio.Event = field(default_factory=anyio.Event)  # (served at once: its file)
    # (Served at once: the tags its first file was asked with, for the requests it began.)
    chosen: tuple[finalform.Recipe | None, int | None] | None = None
    result: Joined | None = None
    error: DashError | None = None
    release: Callable[[], None] | None = None
    upstream_done: bool = False
    capacity: CapacityLease | None = field(default=None, repr=False)
    capacities: list[CapacityLease] = field(default_factory=list, repr=False)
    owner: object = field(default_factory=object, repr=False)
    outlived = False  # a request waiting for it ran out of time while it went on

    def wanted_until(self, deadline: float) -> None:
        self.scope.deadline = max(self.scope.deadline, deadline)

    def attach(self, capacity: CapacityLease | None) -> None:
        if capacity is not None:
            _bind(capacity, self.owner, done=self.upstream_done)
            if self.upstream_done:
                capacity.network_done()
            elif not any(held is capacity for held in self.capacities):
                self.capacities.append(capacity)

    def fetched(self) -> None:
        self.upstream_done = True
        for capacity in self.capacities:
            capacity.network_done()
        self.capacities.clear()


def _bind(capacity: CapacityLease, owner: object, *, done: bool = False) -> None:
    """A lease can belong to only one upstream acquisition, even before its EOF."""
    if capacity.owner is not None and capacity.owner is not owner:
        raise DashError("capacity", "another acquisition owns this admission")
    if not capacity.active and not done:
        raise DashError("capacity", "the upstream admission has ended")
    capacity.owner = owner


def _new_admission(link: Link) -> None:
    if link.reuse_only or (
        link.lease is not None and (not link.lease.active or link.lease.owner is not None)
    ):
        raise DashError("capacity", "a new acquisition needs its own upstream admission")


@dataclass(eq=False)
class _Shape:
    """A representation planned to be served at once: what every file of it is made of -
    one file for every set of tags when its audio is written as a native file (``scans``),
    else today's one MP4 of its segments for all."""

    plan: mpd.Plan
    init: bytes  # the init segment as today's MP4 holds it (an index of its own made free)
    track: int
    track_scale: int | None
    sizes: tuple[int, ...]  # each media segment's size, as it is fetched
    validators: tuple[str | None, ...]  # their strong ETags, when they have them
    seconds: float  # as the manifest's timeline tells it
    began: float  # (the joiner's clock: when its manifest was asked for)
    probes: tuple[int, float]  # segments asked for before the first byte, in how many seconds
    owner: object  # the upstream acquisition its first file's fetching belongs to
    info: native.Init | None = None
    scans: tuple[native.Scanned, ...] | None = None  # None: today's MP4 of the segments
    index: bytes = b""  # today's MP4's index of the segments (``sidx``)
    link: str = ""  # the link it was planned from (what names it when a segment has no ETag)

    def identity(self) -> tuple[list[tuple[int, str | None, int | None]], str | None]:
        """What names a file of it beside its head: every segment's size,
        place in its resource and strong ETag - and the exact link when a segment has no
        strong ETag (the same link and size are one file)."""
        parts = self.plan.media
        segments = [
            (size, validator, part.first)
            for size, validator, part in zip(self.sizes, self.validators, parts, strict=True)
        ]
        return segments, (self.link if None in self.validators else None)


@dataclass(eq=False)
class Stream:
    """A DASH link's audio served at once: its file, and where its segments come from now
    (the latest link's manifest - the same representation as the first's)."""

    key: str
    file: Served
    link: Link
    plan: mpd.Plan
    init: bytes
    urgency: _Wanted  # its fetching's, whichever fill goes on (the requests waiting for it)
    at_once: int
    lasting: float  # how long a fill goes on without a request (the client's wait cap)
    limited: Callable[[float | None], None]
    began: float  # (the joiner's clock: when its manifest was asked for)
    probes: tuple[int, float]  # sizes asked for, in how many seconds
    quality: tuple[str, str] = ("any", "lossless")
    seconds: float = 0.0  # its length, as its index tells it
    track_scale: int | None = None  # the init segment's timescale (its segments' runs)
    job: _Job | None = None  # the fill under way
    spare: Link | None = None  # a newer link, taken when its own one stops working
    used: int = 0
    shown: bool = False  # its shape logged
    relinking: anyio.Lock = field(default_factory=anyio.Lock)
    capacities: list[CapacityLease] = field(default_factory=list, repr=False)
    owner: object = field(default_factory=object, repr=False)
    # What it is kept under (``_name``: the link's track, its tags, a FLAC file's padding),
    # what it is made of, and its native file (None: today's MP4 of the segments).
    name: str = ""
    shape: _Shape | None = field(default=None, repr=False)
    native: native.Native | None = field(default=None, repr=False)
    padding: int | None = None  # a native FLAC file's padding (``native.Native.padding``)
    tags: str | None = None  # the tags it was asked with (written in when ``file.form``)


@dataclass
class _Fetched:
    """A join's segments, fetched into its file: what they are and what was offered."""

    what: str  # "DASH" or "HLS"
    demuxer: str  # how ffmpeg reads the file: "mp4", "mpegts", "aac", "mp3", "ac3", "eac3"
    kind: str | None  # what its audio is copied out as (None: as ffprobe reads it)
    codec: str  # as the manifest names it (for the log)
    bandwidth: int | None
    layout: str
    offered: tuple[str, ...]
    count: int  # media segments
    seconds: float | None  # as the manifest tells it
    protection: str = "none"
    # The offer chosen did not tell its codec (an HLS master's): the audio read is held to
    # the quality range's kind - lossless or not.
    unsure: bool = False
    # A DASH representation whose audio is written as a native file (``delivery.native``),
    # as a file served at once is: no remux.
    native: _Joinable | None = None


@dataclass(frozen=True)
class _Joinable:
    """A DASH join's segments as a native file is made of them: the init segment's audio,
    each segment's scan and strong ETag, and where the segments are in the join's file
    (the init segment's size, then each one's)."""

    info: native.Init
    scans: tuple[native.Scanned, ...]
    validators: tuple[str | None, ...]
    offset: int
    sizes: tuple[int, ...]


@dataclass
class Dash:
    folder: Path
    ffmpeg: str
    ffprobe: str = ""  # (found beside ffmpeg when an HLS join first needs it)
    # DASH manifests are not played, for this reason ([delivery] dash off): HLS playlists
    # are (None: both are).
    dash_off: str | None = None
    max_bytes: int = 1024 * 1024 * 1024  # the kept files in all (the newest whatever its size)
    # Starts a join as background work, so that it outlives the request that started it
    # (False: it was not started - Shijhon is stopping).
    spawn: Callable[[Callable[[], Coroutine[Any, Any, None]]], bool | None] | None = None
    clock: Callable[[], float] = time.monotonic
    # Told of a file served at once once all its segments are there (its fetching ended
    # without a failure): ``delivery/retain.py`` puts it in the library for its plays.
    completed: Callable[[Served], None] | None = None
    _files: OrderedDict[str, Joined] = field(default_factory=OrderedDict)  # oldest use first
    _jobs: dict[str, _Job] = field(default_factory=dict)
    _turns: pacing.Turns = field(default_factory=lambda: pacing.Turns(JOINS_AT_ONCE, TURN))
    _served: OrderedDict[str, Stream] = field(default_factory=OrderedDict)  # served at once
    _planning: dict[str, _Job] = field(default_factory=dict)  # ... being planned
    # Joined instead: why, and until when (the joiner's clock).
    _whole: OrderedDict[str, tuple[str, float]] = field(default_factory=OrderedDict)
    _uses: Iterator[int] = field(default_factory=itertools.count)
    _tagging: KeyedLocks = field(default_factory=KeyedLocks)  # (one copy in final form at a time)
    _opening: KeyedLocks = field(default_factory=KeyedLocks)  # (one file of a set of tags)
    # Origins that answered no multi-range request, until when (the joiner's clock).
    _single: OrderedDict[object, float] = field(default_factory=OrderedDict)
    # What counts toward the size beside the files kept: copies being made (their room is
    # taken before they are written), and files no longer kept that a reader still has.
    _reserved: int = 0
    _leaving: list[Joined | Served] = field(default_factory=list)
    _recheck: bool = False  # the size is looked at again when a file just kept may go

    @property
    def joins_at_once(self) -> int:
        """Joins at once, for everyone together (a setting; changed at once)."""
        return self._turns.total

    @joins_at_once.setter
    def joins_at_once(self, value: int) -> None:
        self._turns.total = value

    def joining(self, key: str) -> bool:
        """Whether a join of ``key`` is under way (or waiting for its turn)."""
        return key in self._jobs

    def outlasts(self, key: str) -> str | None:
        """A request waiting for the join of ``key`` ran out of time: "first" when the join
        goes on for more than a moment yet and no request's time ran out before (a slow
        add-on's timeout counts once a join), "again" when one did, "kept" when its file
        was kept meanwhile; None when it ended without one, or ends now."""
        streams = self._streams_of(key)
        if self._of(key) or any(stream.file.complete for stream in streams):
            return "kept"
        job = self._jobs.get(key) or self._planning.get(key)
        if job is None:  # (fetching a file served at once)
            job = next((stream.job for stream in streams if stream.job is not None), None)
        if job is None or job.scope.deadline - anyio.current_time() <= _MOMENT:
            return None
        said, job.outlived = ("again" if job.outlived else "first"), True
        return said

    def lease(self, kept: Joined | Served) -> Callable[[], None] | None:
        """A kept file held as by a reader - never removed until the call returned is made
        (once) - or None when it is no longer kept."""
        if kept.gone:
            return None
        kept.readers += 1
        done = False

        def release() -> None:
            nonlocal done
            if not done:
                done = True
                self._done_reading(kept)

        return release

    def clear(self) -> int:
        """Files a stop left behind - half-done joins and kept files alike - go (at start,
        before any request). Only files named as this module names them; how many."""
        if not self.folder.is_dir():
            return 0
        removed = 0
        for path in self.folder.iterdir():
            if path.is_file() and _OURS.fullmatch(path.name):
                path.unlink(missing_ok=True)
                removed += 1
        return removed

    def let_go(self, key: str) -> None:
        """The request that began the join of ``key`` no longer wants it (another add-on's
        audio came first): stopped, unless another request waits for it."""
        jobs = [self._jobs.get(key) or self._planning.get(key)]
        if jobs[0] is None:
            jobs = [stream.job for stream in self._streams_of(key) if not stream.file.complete]
        for job in jobs:
            if job is not None and not job.urgency.waiting:
                job.scope.cancel()

    async def joined(
        self,
        link: Link,
        *,
        quality: tuple[str, str],
        at_once: int,
        seconds: float,
        tolerance: float,
        deadline: float,
        lasting: float = 0.0,
        limited: Callable[[float | None], None],
        recipe: finalform.Recipe | None = None,
        not_size: Callable[[], Awaitable[int | None]] | None = None,
        matching: str | None = None,
        any_file: bool = False,
    ) -> Joined:
        """The link's audio as a joined file - kept, being joined, or joined now. A join
        started now goes on for ``lasting`` seconds (the client's wait cap), or until
        ``deadline`` (on the clock) when that is later; one under way, until the latest
        deadline of the requests waiting for it when that is later still. ``quality``: the
        range chosen from (``mpd.plan``). ``seconds``: the catalog's length; audio
        shorter by more than ``tolerance`` (0: no check) is a preview, not kept.
        ``limited``: told the ``Retry-After`` (seconds, or None) of an answer "too many
        requests". The caller's own time bounds its wait: the join goes on without it.
        Raises ``DashError``.

        ``recipe``: the file in its final library form (``delivery/finalform.py``) - the
        placeholder's tags and the reserve written into the join's file once, before its
        size and tag are told and it is kept, so that what a client is sent is what goes
        into the library (``Joined.form``; ``not_size``: gives the silent placeholder's
        size, which a FLAC file does not end up with - asked only when a FLAC file is
        tagged). ``matching``: the strong tag of the file a play began with - that very
        file while it is kept, whatever tags it has. Else a request without tags that
        begins anew (a fetch for the library, which writes its own) takes a file there is;
        one that goes on with a file without tags which is no longer kept has it joined
        again, as it was; one with other tags than the file kept has gets a copy of it
        with its own (``_derived``) - and a file whose format takes none is answered as it
        is. A file a copy was made of stays as long as its uses keep it."""
        until = anyio.current_time() + max(0.01, deadline - self.clock())
        mine = pacing.current() or pacing.Urgency()
        name = _form_key(link.key, recipe)
        while True:
            kept = None
            if matching:  # (the play's own file, by its tag)
                own = next((k for k, j in self._of(link.key) if j.etag == matching), None)
                kept = self._kept(own) if own is not None else None
            if kept is None:
                kept = self._kept(name)
            others = self._of(link.key) if kept is None else []
            if kept is None and others and recipe is None and not matching and any_file:
                # (A fetch for the library, which writes its own tags, takes a file there
                # is; a play without tags gets the file without them, joined if need be.)
                kept = self._kept(others[0][0])  # (the one used last)
            if kept is None and others and recipe is not None and link.key not in self._jobs:
                # Kept with other tags, or with none: this request's copy of it - or, when
                # its format takes no tags, the file as it is.
                kept = await self._derived(link.key, others[0][1], recipe, not_size)
                if kept is None:
                    kept = self._kept(others[0][0])
                    if kept is None:
                        continue  # (gone meanwhile: joined again)
            if kept is not None:
                if link.lease and link.lease.owner is None and not link.reuse_only:
                    link.lease.network_done()
                return kept
            job = self._jobs.get(link.key)
            work = None
            if job is not None:
                job.wanted_until(until)
            else:
                _new_admission(link)
                now = anyio.current_time()
                job = self._jobs[link.key] = _Job(
                    anyio.CancelScope(deadline=max(until, now + max(0.0, lasting))),
                    began=now,
                    release=link.lease.retain() if link.lease else None,
                    capacity=link.lease,
                )
                work = partial(
                    self._run, job, link, quality, max(1, at_once), seconds, tolerance, limited,
                    recipe, not_size,
                )  # fmt: skip
            job.attach(link.lease)
            watching = pacing.watching()
            began = job.waits.joined()
            with job.urgency.wanted(mine):
                if work is not None:
                    if self.spawn is None:
                        await work()
                    elif self.spawn(_background(work)) is False:
                        del self._jobs[link.key]
                        if job.release:
                            job.release()
                        raise DashError("failed", "Shijhon is stopping")
                try:
                    await job.done.wait()
                finally:
                    if watching is not None:  # its waits at the add-on's limits are this one's
                        watching.shared(job.waits, began)
            if job.error is not None:
                raise job.error
            # (Kept still, unless joins that ended meanwhile pushed it out: then again.)

    def _of(self, key: str) -> list[tuple[str, Joined]]:
        """The joined files kept of the link ``key`` - with whatever tags, or none -, the
        one used last first."""
        found = [(k, j) for k, j in self._files.items() if k == key or k.startswith(f"{key}#")]
        return sorted(found, key=lambda item: item[1].used, reverse=True)

    async def _derived(
        self,
        key: str,
        other: Joined,
        recipe: finalform.Recipe | None,
        not_size: Callable[[], Awaitable[int | None]] | None,
    ) -> Joined | None:
        """A link's kept file with ``recipe``'s tags, as a copy of the one kept of it
        (``other``: with other tags, or none) - not joined again. One copy at a time for a
        link, and as one of the few joins at once; its room is counted in the size kept
        before it is written (files not in use make way), as the files' is. The file it is
        a copy of stays: a play that began with it goes on with it. None: no copy - none
        is asked for (``recipe`` None), the file's format takes no tags, or it failed."""
        if recipe is None or not finalform.taggable(other.path):
            return None
        name = _form_key(key, recipe)
        async with self._tagging.hold(key), self._turns.turn():
            kept = self._kept(name)
            if kept is not None:
                return kept
            release = self.lease(other)
            if release is None:
                return None
            copy = self.folder / f".{uuid.uuid4().hex}{other.path.suffix}"
            room = other.size
            self._reserved += room
            self._evict(None)
            try:
                avoid = None
                if not_size is not None and other.path.suffix.lower() == ".flac":
                    avoid = await not_size()

                def make() -> tuple[finalform.Prepared | None, int, str]:
                    shutil.copyfile(other.path, copy)
                    form = finalform.tagged_whole(copy, recipe, avoid)
                    if form is None:
                        return None, 0, ""
                    return form, copy.stat().st_size, _own(_etag(copy))

                try:
                    form, size, etag = await anyio.to_thread.run_sync(make)
                finally:
                    release()
                if form is None:
                    return None
                path = self.folder / f"{key[:24]}-{uuid.uuid4().hex}{copy.suffix}"
                copy.rename(path)  # (whole, or not there at all)
                made = Joined(path, size, etag, other.content_type, other.seconds, form=form)
                self._reserved -= room
                room = 0
                self._keep(name, made)
                return made
            except OSError as exc:
                log.info(
                    "a joined file's copy in final form was not made (%s)",
                    exc.strerror or type(exc).__name__,
                )
                return None
            finally:
                self._reserved -= room
                copy.unlink(missing_ok=True)

    def body(self, joined: Joined, first: int, last: int) -> httpx.AsyncByteStream:
        """Bytes ``first`` to ``last`` of a kept file; it is not removed until the stream
        is closed (or read to its end)."""
        return _Reader(self, joined, first, last)

    def whole(self, kept: Joined | Served) -> bool:
        """Whether a file a play was read from is still kept whole: a joined file, or one
        served at once whose segments have all come - and still among the files kept."""
        if kept.gone:
            return False
        if isinstance(kept, Joined):
            return any(joined is kept for joined in self._files.values())
        return kept.complete and any(stream.file is kept for stream in self._served.values())

    def named(self, tags: frozenset[str]) -> Joined | Served | None:
        """The file kept whole whose entity tag (strong, of its bytes) is one of ``tags``,
        or None."""
        files: list[Joined | Served] = [
            *self._files.values(), *(stream.file for stream in self._served.values())
        ]  # fmt: skip
        return next((f for f in files if f.etag in tags and self.whole(f)), None)

    def reading(self, kept: Joined | Served, first: int, last: int) -> httpx.AsyncByteStream | None:
        """Bytes ``first`` to ``last`` of a file a play was read from, while it is kept
        whole (``whole``) - for a play that goes on with it, its use noted; it is not removed
        until the stream is closed. None: no longer kept whole."""
        if not self.whole(kept):
            return None
        if isinstance(kept, Joined):
            kept.used = next(self._uses)
        else:
            for stream in self._served.values():
                if stream.file is kept:
                    stream.used = next(self._uses)
        return _Reader(self, kept, first, last)

    def holding(self, key: str, etag: str) -> str | None:
        """Which kept file of ``key`` has ``etag``: "complete" (joined), "at_once" (served
        at once) or None - a play goes on with the file it started with."""
        if any(joined.etag == etag for _, joined in self._of(key)):
            return "complete"
        if any(stream.file.etag == etag for stream in self._streams_of(key)):
            return "at_once"
        return None

    def continuing(self, key: str, start: str, capacity: CapacityLease) -> bool:
        """Only the exact fetching job can share its existing upstream admission."""
        whole = self._whole.get(key)
        if start == "at_once" and whole is not None and whole[1] > self.clock():
            start = "complete"
        if start == "complete":
            jobs = [self._jobs.get(key)]
        else:
            jobs = [self._planning.get(key)]
            jobs += [s.job for s in self._streams_of(key) if s.file.filling]
        return any(
            job is not None
            and capacity.active
            and capacity.owner is job.owner
            and not job.upstream_done
            and not job.done.is_set()
            for job in jobs
        )

    def _streams_of(self, key: str) -> list[Stream]:
        """The files served at once of the link ``key`` - one for each set of tags its
        native file was asked with, or today's one MP4 -, the one used last first."""
        found = [stream for stream in self._served.values() if stream.key == key]
        return sorted(found, key=lambda stream: stream.used, reverse=True)

    def _form_of(self, key: str, tags: str | None, padding: int | None) -> Stream | None:
        """The native file served at once of ``key`` asked with ``tags`` (None: none) - of
        a FLAC file, with ``padding`` when a play began with it."""
        for stream in self._streams_of(key):
            same = padding is None or stream.padding is None or stream.padding == padding
            if stream.native is not None and stream.tags == tags and same:
                return stream
        return None

    # --- served at once -----------------------------------------------------------------

    async def served(
        self,
        link: Link,
        *,
        quality: tuple[str, str],
        at_once: int,
        seconds: float,
        tolerance: float,
        deadline: float,
        lasting: float = 0.0,
        limited: Callable[[float | None], None],
        wanted: Wanted | None = None,
        not_size: Callable[[], Awaitable[int | None]] | None = None,
        matching: str | None = None,
        any_file: bool = False,
    ) -> Stream:
        """The link's audio as a file served at once - kept (whole or not), or planned now
        (its manifest, its init segment, every media segment's first bytes or size). Its
        missing segments are fetched in the background, as a join's: for ``lasting``
        seconds (the client's wait cap) from the fetching's start, or until ``deadline``
        (on the clock) when that is later - and later still while a request waits for a
        segment. Another link of the song (a new one, or another listener's) is kept for
        when the segments' own link stops working (``_segment``). The arguments are
        ``joined``'s. Raises ``DashError`` - "whole" when the link is to be joined instead.

        A representation whose audio is written as a native file (``delivery.native``) has
        one file for each set of tags: ``wanted`` tells the request's - asked once the
        representation is planned (a catalog song's tags may be computed meanwhile) - and a
        FLAC file's padding when a play began with one; ``not_size``: the silent
        placeholder's size, which a new FLAC file does not end up with. ``matching``: the
        strong tag of the file a play began with - that very file while it is kept.
        ``any_file``: a request that writes its own tags (a fetch for the library) takes a
        file there is, whatever tags it has; any other request without tags (a play whose
        tags could not be had) gets the file without them. Today's MP4 of the segments is
        one file for every request."""
        until = anyio.current_time() + max(0.01, deadline - self.clock())
        mine = pacing.current() or pacing.Urgency()
        chosen: tuple[finalform.Recipe | None, int | None] | None = None
        while True:
            whole = self._whole.get(link.key)
            if whole is not None and whole[1] > self.clock():
                raise DashError("whole", whole[0])
            streams = self._streams_of(link.key)
            stream = next((s for s in streams if matching and s.file.etag == matching), None)
            if stream is None and streams:
                if streams[0].native is None:
                    stream = streams[0]  # (today's MP4: one file for every set of tags)
                elif chosen is None:
                    chosen = await wanted() if wanted is not None else (None, None)
                    continue  # (looked at again: it waited)
                elif chosen == (None, None) and any_file:
                    # (A fetch for the library, which writes its own tags, takes a file
                    # there is - as a join's does.)
                    stream = streams[0]
                else:
                    recipe, padding = chosen
                    tags = recipe.tags if recipe is not None else None
                    stream = self._form_of(link.key, tags, padding)
                    if stream is None:
                        stream = await self._another_form(
                            streams[0], link, recipe, padding, not_size
                        )
                        if stream is None:
                            continue  # (dropped meanwhile: planned again)
            if stream is not None:
                if not stream.file.complete and link.lease is not None:
                    _bind(link.lease, stream.owner)
                    if stream.job is not None and stream.file.filling:
                        stream.job.attach(link.lease)
                self._served.move_to_end(stream.name)
                stream.used = next(self._uses)
                if not stream.file.complete and stream.link.url != link.url:
                    # Another link of the song (a new one, or another listener's): taken
                    # when the segments' own one stops working.
                    stream.spare = link
                if link.lease is not None:
                    # A cached file outlives its previous reader's capacity lease.
                    # Every new reader takes its own current lease, also once complete.
                    stream.link = replace(stream.link, lease=link.lease)
                    if stream.file.complete:
                        if link.lease.owner is None and not link.reuse_only:
                            link.lease.network_done()
                    elif not any(capacity is link.lease for capacity in stream.capacities):
                        stream.capacities.append(link.lease)
                if not stream.file.complete:
                    self._fill(stream, until)
                return stream
            job = self._planning.get(link.key)
            work = None
            if job is not None:
                job.wanted_until(until)
            else:
                _new_admission(link)
                now = anyio.current_time()
                job = self._planning[link.key] = _Job(
                    anyio.CancelScope(deadline=max(until, now + max(0.0, lasting))),
                    began=now,
                    release=link.lease.retain() if link.lease else None,
                    capacity=link.lease,
                )
                work = partial(
                    self._plan_and_fill, job, link, quality, max(1, at_once), seconds,
                    tolerance, lasting, limited, wanted, not_size,
                )  # fmt: skip
            job.attach(link.lease)
            watching = pacing.watching()
            began = job.waits.joined()
            with job.urgency.wanted(mine):
                if work is not None and (
                    self.spawn is None or self.spawn(_background(work)) is False
                ):
                    del self._planning[link.key]
                    if job.release:
                        job.release()
                    raise DashError("failed", "Shijhon is stopping")
                try:
                    await job.planned.wait()
                finally:
                    if watching is not None:  # its waits at the add-on's limits are this one's
                        watching.shared(job.waits, began)
            if job.error is not None:
                raise job.error
            if work is not None and job.chosen is not None:
                chosen = job.chosen  # (the request that began it: its tags were asked)
            # (Kept now, unless files kept meanwhile pushed it out: then again.)

    async def _another_form(
        self,
        sibling: Stream,
        link: Link,
        recipe: finalform.Recipe | None,
        padding: int | None,
        not_size: Callable[[], Awaitable[int | None]] | None,
    ) -> Stream | None:
        """A native file of the representation ``sibling`` is of, with other tags than it
        has: made from what was planned (nothing asked again), its segments taken from the
        files of its other tags where they are there already. Its fetching is an upstream
        acquisition of its own (its owner: a request's admission binds to one file's
        fetching only, and one that is another's takes a new one). One at a time for a set
        of tags; None when the sibling is no longer kept."""
        tags = recipe.tags if recipe is not None else None
        async with self._opening.hold(f"{sibling.key}#{tags}"):
            if self._served.get(sibling.name) is not sibling or sibling.shape is None:
                return None
            found = self._form_of(sibling.key, tags, padding)
            if found is not None:
                return found
            stream = await self._open(
                sibling.shape, sibling.link, recipe, padding, not_size, job=None,
                at_once=sibling.at_once, lasting=sibling.lasting, limited=sibling.limited,
                quality=sibling.quality, owner=object(),
            )  # fmt: skip
            if self._served.get(sibling.name) is not sibling:  # (dropped meanwhile)
                self._retire(stream.file)
                return None
            stream.plan, stream.link = sibling.plan, sibling.link
            self._keep_stream(stream)
            return stream

    async def ready(self, stream: Stream, index: int) -> None:
        """Until media segment ``index`` of a file served at once is there - for a request
        about to answer (its own time bounds the wait). Raises ``DashError``."""
        mine = pacing.current() or pacing.Urgency()
        try:
            with stream.urgency.wanted(mine):
                await stream.file.present(index, partial(self._again, stream))
        except DashError:
            raise
        except OSError as exc:
            raise DashError(
                "failed", f"cannot write the file ({exc.strerror or 'OSError'})"
            ) from None
        except Exception as exc:  # (a fill's own failure: a segment of another size)
            raise DashError("error", f"unexpected {type(exc).__name__}") from None

    def stream_body(self, stream: Stream, first: int, last: int) -> httpx.AsyncByteStream:
        """Bytes ``first`` to ``last`` of a file served at once, each segment's as soon as
        it is there; the file is not removed until the stream is closed. A segment that
        does not come (its fetching failed, or took the client's wait cap) ends the answer
        early, as a source's broken answer would."""
        return _StreamReader(self, stream, first, last, pacing.current() or pacing.Urgency())

    async def copied_out(self, source: Path, out: Path, kind: str) -> float:
        """A file served at once (``source``, read whole), its audio copied as it is into
        ``out`` as a join's is - a native FLAC, an MP3 or a fast-start M4A (``kind``): what
        the library gets. Its length (seconds). Raises ``DashError``."""
        return await copy_out(self.ffmpeg, source, out, kind)

    async def _segment_at(self, stream: Stream, index: int, mine: pacing.Urgency) -> None:
        """A reader's wait for a segment in the middle of its answer: for up to the
        client's wait cap (its fetching goes on that long too); its failure ends the
        answer early (an ``httpx`` error, as a source's broken answer)."""
        if stream.file.has(index):
            return
        until = anyio.current_time() + max(1.0, stream.lasting)
        if stream.job is not None:
            stream.job.wanted_until(until)
        try:
            with anyio.fail_after(max(1.0, stream.lasting)), stream.urgency.wanted(mine):
                await stream.file.present(index, partial(self._again, stream))
        except TimeoutError:
            log.info("DASH from %s: a segment did not come in time", stream.link.name)
            raise httpx.ReadTimeout("a DASH segment did not come in time") from None
        except Exception as exc:
            reason = str(exc) if isinstance(exc, DashError) else type(exc).__name__
            log.info("DASH from %s: a segment could not be fetched: %s", stream.link.name, reason)
            raise httpx.ReadError(f"a DASH segment could not be fetched: {reason}") from None

    def _again(self, stream: Stream) -> None:
        """A fill of ``stream`` for a reader that waits for a segment (none is under way)."""
        self._fill(stream, anyio.current_time() + max(1.0, stream.lasting))

    def _fill(self, stream: Stream, until: float) -> None:
        """The stream's missing segments fetched in the background - by the fill under way
        (it goes on until ``until`` at least, on anyio's clock), or by one started now for
        the client's wait cap. Raises ``DashError`` when none can start (a stop)."""
        if stream.file.complete:
            return
        if stream.job is not None and stream.file.filling:
            stream.job.wanted_until(until)
            return
        if self._served.get(stream.name) is not stream:  # (dropped: another file now)
            raise DashError("changed", "the file served is not the link's any more")
        if stream.link.lease is not None:
            _bind(stream.link.lease, stream.owner)
        now = anyio.current_time()
        job = stream.job = _Job(
            anyio.CancelScope(deadline=max(until, now + max(0.0, stream.lasting))),
            began=now,
            urgency=stream.urgency,
            release=stream.link.lease.retain() if stream.link.lease else None,
            capacity=stream.link.lease,
            owner=stream.owner,
        )
        job.attach(stream.link.lease)
        stream.file.started()
        if (
            self.spawn is None
            or self.spawn(_background(partial(self._filling, stream, job))) is False
        ):
            if job.release:
                job.release()
            stream.job = None
            failure = DashError("failed", "Shijhon is stopping")
            stream.file.stopped(failure)
            raise failure

    async def _plan_and_fill(
        self,
        job: _Job,
        link: Link,
        quality: tuple[str, str],
        at_once: int,
        seconds: float,
        tolerance: float,
        lasting: float,
        limited: Callable[[float | None], None],
        wanted: Wanted | None = None,
        not_size: Callable[[], Awaitable[int | None]] | None = None,
    ) -> None:
        """A file served at once, planned (``_plan``) and kept; then its segments fetched,
        as its first fill."""
        stream: Stream | None = None
        try:
            with pacing.watched(job.waits), pacing.urgent(job.urgency):
                with job.scope:
                    # One of the few at once (the song being played does not wait).
                    async with self._turns.turn():
                        stream = await self._plan(
                            job, link, quality, at_once, seconds, tolerance, lasting, limited,
                            wanted, not_size,
                        )  # fmt: skip
                        job.planned.set()  # (the requests waiting answer from here)
                        if self._planning.get(link.key) is job:  # (its fill: ``stream.job``)
                            del self._planning[link.key]
                        await stream.file.fill(partial(self._segment, stream), at_once)
                if job.scope.cancelled_caught and stream is None:
                    waits = pacing.watching()
                    held = waits.held(_MOMENT) if waits is not None else None
                    job.error = (
                        DashError("paced", held)
                        if held is not None
                        else DashError("timeout", "timeout while reading the segments' sizes")
                    )
        except DashError as exc:
            job.error = exc
            if exc.kind == "whole":
                self._joined_instead(link.key, str(exc))
        except OSError as exc:  # its files (a full disk): not the add-on's doing
            reason = exc.strerror or type(exc).__name__
            job.error = DashError("failed", f"cannot write the file ({reason})")
        except Exception as exc:  # fetching must not break playback
            log.warning("DASH from %s failed: %s", link.name, type(exc).__name__)
            job.error = DashError("error", f"unexpected {type(exc).__name__}")
        finally:
            if stream is None and job.error is None:  # canceled (a stop)
                job.error = DashError("failed", "the join was stopped")
            self._ended(stream, job, link)

    async def _filling(self, stream: Stream, job: _Job) -> None:
        """A later fill of a file served at once: its missing segments."""
        try:
            with pacing.watched(job.waits), pacing.urgent(job.urgency), job.scope:
                async with self._turns.turn():
                    await stream.file.fill(partial(self._segment, stream), stream.at_once)
        except DashError as exc:
            job.error = exc
        except OSError as exc:
            reason = exc.strerror or type(exc).__name__
            job.error = DashError("failed", f"cannot write the file ({reason})")
        except Exception as exc:
            log.warning("DASH from %s failed: %s", stream.link.name, type(exc).__name__)
            job.error = DashError("error", f"unexpected {type(exc).__name__}")
        finally:
            self._ended(stream, job, stream.link)

    def _ended(self, stream: Stream | None, job: _Job, link: Link) -> None:
        """A planning's or a fill's end: what it leaves, and what is said of it."""
        if self._planning.get(link.key) is job:
            del self._planning[link.key]
        if stream is not None:
            if stream.job is job:  # (not when a newer fill has begun meanwhile)
                stream.job = None
                if stream.file.filling:  # (it never began: its turn did not come)
                    stream.file.stopped(job.error or DashError("timeout", "no turn in time"))
            if job.error is not None and job.error.kind in ("changed", "unsupported"):
                self._drop(stream)  # another file than the one served: never served on
                if job.error.kind == "unsupported":  # (the join says why, from now on)
                    self._joined_instead(stream.key, str(job.error))
            if stream.file.complete and job.error is None:
                if self.completed is not None:
                    try:
                        self.completed(stream.file)
                    except Exception as exc:  # (its capacities are released all the same)
                        log.warning("keeping a DASH song failed: %s", type(exc).__name__)
                job.fetched()
                for capacity in stream.capacities:
                    capacity.network_done()
                stream.capacities.clear()
                log.debug(
                    "DASH from %s: all %d segment(s) in %.2fs, %d bytes kept",
                    link.name,
                    len(stream.plan.media),
                    self.clock() - stream.began,
                    stream.file.size,
                )
        if job.error is not None and not job.urgency.waiting:  # (no request tells it)
            log.info(
                "DASH from %s ended after %.1fs without %s, no request waiting for it: %s",
                link.name,
                anyio.current_time() - job.began,
                "every segment" if stream is not None else "a file",
                job.error,
            )
        job.planned.set()
        job.done.set()
        if job.release:
            job.release()

    async def _plan(
        self,
        job: _Job,
        link: Link,
        quality: tuple[str, str],
        at_once: int,
        seconds: float,
        tolerance: float,
        lasting: float,
        limited: Callable[[float | None], None],
        wanted: Wanted | None = None,
        not_size: Callable[[], Awaitable[int | None]] | None = None,
    ) -> Stream:
        """The representation planned (``_shape``), and its file for the request that began
        it opened and kept - with that request's tags, asked once it is planned, when its
        audio is written as a native file."""
        shape = await self._shape(job, link, quality, at_once, seconds, tolerance, limited)
        chosen: tuple[finalform.Recipe | None, int | None] = (None, None)
        if shape.scans is not None and wanted is not None:
            chosen = await wanted()
        job.chosen = chosen
        stream = await self._open(
            shape, link, *chosen, not_size, job=job, at_once=at_once, lasting=lasting,
            limited=limited, quality=quality,
        )  # fmt: skip
        stream.file.started()
        self._keep_stream(stream)
        return stream

    async def _shape(
        self,
        job: _Job,
        link: Link,
        quality: tuple[str, str],
        at_once: int,
        seconds: float,
        tolerance: float,
        limited: Callable[[float | None], None],
    ) -> _Shape:
        """The manifest, its init segment, and what every media segment is before the first
        byte: for a native file, its ``moof`` (``_scanned``; of byte ranges of one file, in
        one multi-range request: ``_gathered``), else its size and ETag from one byte."""
        began = self.clock()
        data, address = await self._manifest(link, limited)
        if hls.listed(data):  # (an HLS playlist is joined first)
            raise DashError("whole", "an HLS playlist")
        if self.dash_off is not None:
            raise DashError("failed", f"DASH is off ({self.dash_off})")
        try:
            plan = mpd.plan(data, address, quality)
        except mpd.OutOfRange as exc:
            raise DashError("range", str(exc)) from None
        except mpd.Unsupported as exc:
            raise DashError("unsupported", str(exc)) from None
        if plan.seconds is not None and _short(plan.seconds, seconds, tolerance):
            raise DashError("short", "a preview", seconds=plan.seconds)
        if plan.whole or plan.init is None or plan.durations is None:
            raise DashError("whole", "segments the file cannot index")
        length = sum(plan.durations) / plan.timescale  # (what the index will say)
        if _short(length, seconds, tolerance):
            raise DashError("short", "a preview", seconds=length)
        media = plan.media
        ranged = all(part.first is not None for part in media)
        gathered: dict[tuple[int, int], bytes] | None = None
        validator: str | None = None
        raw: bytes | None = None
        asked = [0]  # (requests made before the first byte, for the log)
        probing = self.clock()
        if ranged and plan.kind in native.OUTPUTS and self._multirange(media[0].url):
            found = await self._gathered(link, plan, limited, at_once, asked)
            if found is not None:
                gathered, validator = found
                if plan.init.first is not None and plan.init.url == media[0].url:
                    raw = gathered.get((plan.init.first, plan.init.last or 0))
                    if raw is not None and len(raw) != plan.init.size:
                        raw = None  # (not all of it: asked for on its own)
        if raw is None:
            fetched = await self._retried(link, plan.init, limited, limit=MAX_INIT_BYTES)
            assert isinstance(fetched, bytes)
            raw = fetched
        inspected = await anyio.to_thread.run_sync(mpd.inspect, raw)
        if inspected.encrypted:
            raise DashError("unsupported", "encrypted audio")
        track = segmented.track_id(raw)
        if track is None:
            raise DashError("whole", "an init segment without a track")
        try:
            init = segmented.unindexed(raw)
        except ValueError:
            raise DashError("whole", "an init segment that is not whole boxes") from None
        info: native.Init | None = None
        if plan.kind in native.OUTPUTS and (gathered is not None or not ranged):
            try:
                info = native.read_init(raw, plan.kind)
            except native.Unsupported as exc:
                log.debug("DASH from %s: served as an MP4 of its segments: %s", link.name, exc)
        scans: list[native.Scanned] | None = None
        found_probes: list[Probe] | None
        if info is not None and gathered is not None:
            scans = await self._scanned_ranges(link, info, media, gathered, limited, asked)
            found_probes = [Probe(part.size or 0, validator) for part in media]
        elif info is not None:
            found_probes, scans = await self._scanned(link, info, media, limited, at_once, asked)
        else:
            asked[0] += sum(1 for part in media if part.first is None)
            found_probes = await segmented.probed(
                len(media),
                lambda n: self._probe(link, media[n], limited),
                min(PROBES_AT_ONCE, 2 * max(1, at_once)),
            )
        probed = self.clock() - probing
        if found_probes is None:
            raise DashError("whole", "a segment that tells no size")
        sizes = tuple(told.size for told in found_probes)
        if max(sizes) > MAX_SEGMENT_BYTES:
            raise DashError("unsupported", "a segment over the size limit")
        if scans is not None:
            assert info is not None
            try:  # (whether a file can be written of them: not the file yet - its tags)
                planned = await anyio.to_thread.run_sync(native.assemble, info, scans, None)
            except native.Unsupported as exc:
                log.debug("DASH from %s: served as an MP4 of its segments: %s", link.name, exc)
                scans = None
            else:  # (as long as its edit shows it: a preview may say so there alone)
                if _short(planned.seconds, seconds, tolerance):
                    raise DashError("short", "a preview", seconds=planned.seconds)
        index = b""
        if scans is None:
            try:
                index = segmented.index_box(
                    track, plan.timescale, plan.earliest, list(sizes), plan.durations
                )
            except ValueError as exc:
                raise DashError("whole", str(exc)) from None
        return _Shape(
            plan, init, track, inspected.timescale, sizes,
            tuple(told.validator for told in found_probes), length, began, (asked[0], probed),
            job.owner, info, tuple(scans) if scans is not None else None, index, link.url,
        )  # fmt: skip

    async def _open(
        self,
        shape: _Shape,
        link: Link,
        recipe: finalform.Recipe | None,
        padding: int | None,
        not_size: Callable[[], Awaitable[int | None]] | None,
        *,
        job: _Job | None,
        at_once: int,
        lasting: float,
        limited: Callable[[float | None], None],
        quality: tuple[str, str],
        owner: object | None = None,
    ) -> Stream:
        """A file of ``shape`` (not kept yet): its native file with ``recipe``'s tags (a
        FLAC file's ``padding`` when a play began with one, else one that keeps it from the
        silent placeholder's size), or today's MP4 of the segments. Its fetching is ``job``
        (the planning's, which goes on into its first fill) or one begun when it is
        served (None)."""
        made: native.Native | None = None
        content_type, suffix, form = segmented.CONTENT_TYPE, ".mp4", None
        if shape.scans is not None:
            assert shape.info is not None
            avoid = None
            if recipe is not None and padding is None and shape.info.kind == "flac":
                avoid = await not_size() if not_size is not None else None
            try:
                made = await anyio.to_thread.run_sync(
                    partial(
                        native.assemble, shape.info, shape.scans, recipe, not_size=avoid,
                        padding=padding,
                    )
                )  # fmt: skip
            except native.Unsupported as exc:  # (its tags: written when it is kept)
                log.info("DASH from %s: served without its tags (%s)", link.name, exc)
                made = await anyio.to_thread.run_sync(
                    native.assemble, shape.info, shape.scans, None
                )
            layout = segmented.Layout(made.head, made.sizes)
            segments, named_by = shape.identity()
            etag = native.etag(link.key, made.head, segments, named_by)
            content_type, suffix, form = made.content_type, made.suffix, made.form
        else:
            layout = segmented.Layout(shape.init + shape.index, shape.sizes)
            named_by = shape.identity()[1]
            etag = segmented.served_etag(layout.head, shape.validators, link.key, named_by)
        if layout.total > MAX_FILE_BYTES:
            raise DashError("unsupported", "audio over the size limit")
        self.folder.mkdir(parents=True, exist_ok=True)
        path = self.folder / f"{link.key[:24]}-{uuid.uuid4().hex}{suffix}"
        try:
            await anyio.to_thread.run_sync(segmented.create, path, layout)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        file = Served(
            layout, path=path, etag=etag, kind=shape.plan.kind, validators=shape.validators,
            content_type=content_type, native=made is not None, form=form,
        )  # fmt: skip
        file.kept_at = self.clock()
        tags = recipe.tags if recipe is not None else None
        name = _form_key(link.key, recipe) if made is not None else link.key
        if made is not None and made.padding not in (None, finalform.RESERVE):
            name += f"+{made.padding}"
        return Stream(
            link.key, file, link, shape.plan, shape.init,
            job.urgency if job is not None else _Wanted(), at_once, lasting, limited,
            shape.began, shape.probes, quality=quality,
            seconds=made.seconds if made is not None else shape.seconds,
            track_scale=shape.track_scale, job=job,
            capacities=[link.lease] if link.lease and job is not None else [],
            owner=owner if owner is not None else shape.owner, name=name, shape=shape,
            native=made,
            padding=made.padding if made is not None else None, tags=tags,
        )  # fmt: skip

    def _joined_instead(self, key: str, why: str) -> None:
        """The track is joined, not served at once, for a while."""
        self._whole.pop(key, None)
        self._whole[key] = (why, self.clock() + WHOLE_SECONDS)
        while len(self._whole) > WHOLE_KEYS:
            self._whole.popitem(last=False)

    def _keep_stream(self, stream: Stream) -> None:
        stream.used = next(self._uses)
        old = self._served.pop(stream.name, None)
        if old is not None:
            self._drop(old)
        if stream.native is None:  # (today's MP4: the link's one file - none of a shape before)
            for other in self._streams_of(stream.key):
                self._drop(other)
        elif any(other.shape is not stream.shape for other in self._streams_of(stream.key)):
            for other in self._streams_of(stream.key):  # (of another plan: not this one's)
                if other.shape is not stream.shape:
                    self._drop(other)
        self._served[stream.name] = stream
        self._evict(stream.file)

    def _drop(self, stream: Stream) -> None:
        """A file served at once is no longer kept: its fill ends, its readers finish what
        is there (a segment still missing ends their answers)."""
        if self._served.get(stream.name) is stream:
            del self._served[stream.name]
        if stream.job is not None:
            stream.job.scope.cancel()
        self._retire(stream.file)

    async def _relinked(self, stream: Stream, link: Link) -> bool:
        """The stream's segments from ``link`` from now on - its manifest read first: True
        when it offers the same representation (the same init segment, segments and
        durations) and every segment is shown to be the same as before: its size, its place
        in its resource and the strong ETag it had (a byte range of one file by that
        file's). A file whose segments had no strong ETag is not continued on another
        link, and one whose new segments have another or none is another file: the stream
        is dropped (False), never served on under its ETag."""
        async with stream.relinking:
            if stream.link.url == link.url or stream.file.complete:
                return self._served.get(stream.name) is stream
            limited = stream.limited
            data, address = await self._manifest(link, limited)
            try:
                plan = mpd.plan(data, address, stream.quality)
            except mpd.Unsupported:
                plan = None
            old = stream.plan
            same = plan is not None and (
                (plan.kind, plan.codec, plan.durations, plan.timescale, plan.earliest)
                == (old.kind, old.codec, old.durations, old.timescale, old.earliest)
                and [(p.first, p.last) for p in plan.media]
                == [(p.first, p.last) for p in old.media]
                and plan.init is not None
                and None not in stream.file.validators  # (else: the same link only)
            )
            if plan is not None and same:
                assert plan.init is not None
                raw = await self._retried(link, plan.init, limited, limit=MAX_INIT_BYTES)
                assert isinstance(raw, bytes)
                try:
                    same = segmented.unindexed(raw) == stream.init
                except ValueError:
                    same = False
            if plan is None or not same:
                log.info("DASH from %s: a new link to another file than the one served", link.name)
                self._drop(stream)
                return False
            found = await segmented.probed(
                len(plan.media),
                lambda n: self._probe(link, plan.media[n], limited),
                min(PROBES_AT_ONCE, 2 * max(1, stream.at_once)),
            )
            sizes = stream.shape.sizes if stream.shape is not None else stream.file.layout.sizes
            if found is None or tuple(p.size for p in found) != sizes:
                log.info("DASH from %s: a new link to another file than the one served", link.name)
                self._drop(stream)
                return False
            told = list(found)
            # (A byte range of one file tells its size without a request: that file's ETag
            # is asked for by one byte of it, once for each file.)
            files: dict[str, str | None] = {}
            for n, part in enumerate(plan.media):
                if part.first is None:
                    continue
                if part.url not in files:
                    answer = await self._range(
                        link, mpd.Part(part.url, part.first, part.first), limited
                    )
                    files[part.url] = answer[3] if answer is not None else None
                told[n] = Probe(told[n].size, files[part.url])
            if tuple(p.validator for p in told) != stream.file.validators:
                log.info("DASH from %s: a new link to another file than the one served", link.name)
                self._drop(stream)
                return False
            stream.link, stream.plan = link, plan
            if stream.spare is link:
                stream.spare = None
            return True

    async def _segment(self, stream: Stream, index: int) -> bytes:
        """Media segment ``index`` of a file served at once, as the file holds it. Of a
        native file, its audio: the segment of the size its scan told, whose ``moof`` says
        what its scan's did (``native.check``) - taken from the file of the
        representation's other tags when it is there already. Of today's MP4: of the size
        its probe told, a movie fragment of about the duration the index gives it, not
        encrypted; its index of its own made a ``free`` box (``segmented.neutral``). When
        its link stops working (403, 410, 412) and a newer one has come, the stream takes
        that one - the same representation, or it is dropped - and asks again."""
        file = stream.file
        if stream.native is not None:
            copied = await self._sibling(stream, index)
            if copied is not None:
                return copied
        link, part = stream.link, stream.plan.media[index]
        try:
            data = await self._retried(
                link,
                part,
                stream.limited,
                limit=MAX_SEGMENT_BYTES,
                validator=file.validators[index],
            )
        except DashError as exc:
            if exc.kind != "expired":
                raise
            if stream.link is link:  # (not taken meanwhile by another segment's fetch)
                newer = stream.spare
                if newer is None or newer.url == link.url:
                    raise
                try:
                    taken = await self._relinked(stream, newer)
                except DashError:
                    if stream.spare is newer:  # (its manifest did not answer: not again)
                        stream.spare = None
                    raise
                if not taken:
                    raise DashError("changed", "a new link to another file") from None
            return await self._segment(stream, index)
        assert isinstance(data, bytes)
        if stream.native is not None and stream.shape is not None:
            info, scans = stream.shape.info, stream.shape.scans
            assert info is not None and scans is not None
            if len(data) != stream.shape.sizes[index]:
                raise DashError("changed", "a segment of another size than its scan told")
            try:
                await anyio.to_thread.run_sync(native.check, info, scans[index], data)
            except native.Unsupported:
                raise DashError("changed", "a segment that is not the one it was") from None
            data = stream.native.payload(index, data)
        else:
            if len(data) != file.layout.sizes[index]:
                raise DashError("changed", "a segment of another size than its probe told")
            try:
                data = segmented.neutral(data)
            except ValueError as exc:
                raise DashError("unsupported", str(exc)) from None
            found = await anyio.to_thread.run_sync(mpd.inspect, data)
            if found.encrypted:
                raise DashError("unsupported", "encrypted audio")
            durations = stream.plan.durations
            if stream.track_scale and found.units and durations is not None:
                told = durations[index] / stream.plan.timescale
                if abs(found.units / stream.track_scale - told) > max(1.0, told / 4):
                    raise DashError(
                        "unsupported", "a segment of another length than the manifest's"
                    )
        if not stream.shown:
            stream.shown = True
            self._shown(stream)
        return data

    async def _sibling(self, stream: Stream, index: int) -> bytes | None:
        """Segment ``index``'s audio from the native file of the same representation with
        other tags, when it has it (the same bytes at another offset), or None."""
        for other in list(self._served.values()):
            if other is stream or other.shape is not stream.shape or other.native is None:
                continue
            if not other.file.has(index) or other.file.gone:
                continue
            release = self.lease(other.file)
            if release is None:
                continue
            try:
                at, size = other.file.layout.offsets[index], other.file.layout.sizes[index]
                data = await anyio.to_thread.run_sync(_read_span, other.file.path, at, size)
            except OSError:
                continue
            finally:
                release()
            if len(data) == stream.file.layout.sizes[index]:
                return data
        return None

    def _shown(self, stream: Stream) -> None:
        """The shape of a file served at once, at debug (no address), once its first
        segment is there."""
        plan = stream.plan
        count, seconds = stream.probes
        log.debug(
            "DASH from %s: static, %s, %d representation(s) (%s), chose %s %dk, %d segment(s),"
            " %s, protection none, served at once: %d probe(s) in %.2fs, first byte after"
            " %.2fs, %d bytes",
            stream.link.name,
            plan.layout,
            len(plan.offered),
            ", ".join(plan.offered),
            plan.codec,
            round(plan.bandwidth / 1000),
            len(plan.media),
            f"{plan.seconds:.1f}s" if plan.seconds else "no length given",
            count,
            seconds,
            self.clock() - stream.began,
            stream.file.size,
        )

    async def _probe(
        self, link: Link, part: mpd.Part, limited: Callable[[float | None], None]
    ) -> Probe | None:
        """A media segment's size and ETag, from one byte of it (asked for once more after
        an HTTP 5xx or a broken connection); None when the answer tells no size (no range
        answered). A byte range of a file the manifest names is its size already."""
        if part.size is not None:
            return Probe(part.size)
        probe = mpd.Part(part.url, 0, 0)

        async def read(response: httpx.Response, begun: Callable[[], None]) -> Probe | None:
            return await _probed(response, begun, limited)

        try:
            return await self._ask(link, probe, limited, read)
        except _Broken:
            pass
        try:
            return await self._ask(link, probe, limited, read)
        except _Broken as exc:
            raise DashError("error", f"{exc}, asked twice") from None

    async def _scanned(
        self,
        link: Link,
        info: native.Init,
        media: tuple[mpd.Part, ...],
        limited: Callable[[float | None], None],
        at_once: int,
        asked: list[int],
    ) -> tuple[list[Probe] | None, list[native.Scanned] | None]:
        """Every media segment's size and ETag, and what its first bytes tell for a native
        file (``native.Scan``), a few at once as the probes are (each an audio opening):
        one range each - ``native.PREFIX`` bytes of the first ``LEARNED_AFTER``, then what
        those needed (``_learned``) - and a second one only for a ``moof`` longer than
        that. A segment of several movie fragments, or one the scan refuses, keeps today's
        MP4 for the representation: the scans end there (None), and the segments not asked
        for yet are probed for their size alone. (None, None) as soon as one tells no
        size. A segment that is a byte range of a file (in a list that mixes them with
        files) is read in its own coordinates, its size the range's. ``asked``: counts
        the requests made."""
        scans: list[native.Scanned | None] = [None] * len(media)
        state = {"native": True, "done": 0, "largest": 0, "samples": 0}

        async def one(index: int) -> Probe | None:
            part = media[index]
            if not state["native"]:
                if part.first is None:
                    asked[0] += 1
                return await self._probe(link, part, limited)
            prefix = native.PREFIX if state["done"] < LEARNED_AFTER else _learned(state["largest"])
            first = 4 if info.kind == "mp3" and index == 0 else 0  # (the frame the Info copies)
            scan = native.Scan(info, prefix=prefix, first=first)
            told: Probe | None = None
            ranges = 0
            while (want := scan.want()) is not None:
                if told is not None and (ranges >= 2 or scan.fragments or not state["native"]):
                    state["native"] = False  # (several fragments, or more than two ranges)
                    return told
                at = part.first or 0  # (where the segment begins in what its address names)
                last = want[1] if part.last is None else min(part.last, at + want[1])
                asked[0] += 1
                answer = await self._range(link, mpd.Part(part.url, at + want[0], last), limited)
                if answer is None:
                    return None
                start, data, size, tag = answer
                start -= at
                if part.size is not None:
                    size = part.size  # (the range's: the file's own size is told)
                if told is not None and (size, tag) != (told.size, told.validator):
                    raise DashError("changed", "a segment changed while it was read")
                told = Probe(size, tag)
                ranges += 1
                try:
                    scan.feed(start, data, size)
                except native.Unsupported as exc:
                    if state["native"]:
                        log.debug(
                            "DASH from %s: served as an MP4 of its segments: %s", link.name, exc
                        )
                    state["native"] = False
                    return told
            assert told is not None
            result = scan.result()
            state["samples"] += len(result.sizes)
            if len(result.spans) > 1 or state["samples"] > native.MAX_SAMPLES:
                state["native"] = False  # (several fragments, read in one range: as above)
                return told
            scans[index] = result
            state["done"] += 1
            state["largest"] = max(state["largest"], result.spans[0][0] + len(result.first))
            return told

        found = await segmented.probed(len(media), one, min(PROBES_AT_ONCE, 2 * max(1, at_once)))
        if found is None:
            return None, None
        if not state["native"] or any(scan is None for scan in scans):
            return found, None
        return found, [scan for scan in scans if scan is not None]

    async def _scanned_ranges(
        self,
        link: Link,
        info: native.Init,
        media: tuple[mpd.Part, ...],
        gathered: dict[tuple[int, int], bytes],
        limited: Callable[[float | None], None],
        asked: list[int],
    ) -> list[native.Scanned] | None:
        """What the first bytes of every media segment that is a byte range of one file
        tell (``_gathered`` asked for them), each ``moof`` longer than that asked for by a
        range of its own; None - today's MP4 - for a segment of several movie fragments or
        one the scan refuses."""
        scans: list[native.Scanned] = []
        samples = 0
        for index, part in enumerate(media):
            assert part.first is not None and part.size is not None
            first = 4 if info.kind == "mp3" and index == 0 else 0
            scan = native.Scan(info, prefix=native.PREFIX, first=first)
            data = gathered.get((part.first, min(part.last or 0, part.first + native.PREFIX - 1)))
            if data is None:
                return None
            try:
                await anyio.to_thread.run_sync(scan.feed, 0, data, part.size)
                while (want := scan.want()) is not None:
                    if scan.fragments:  # (another fragment: today's MP4)
                        return None
                    wanted = mpd.Part(
                        part.url, part.first + want[0], min(part.last or 0, part.first + want[1])
                    )
                    asked[0] += 1
                    answer = await self._range(link, wanted, limited)
                    if answer is None:
                        return None
                    await anyio.to_thread.run_sync(scan.feed, want[0], answer[1], part.size)
                    if scan.want() is not None:  # (more than two ranges: today's MP4)
                        return None
                result = scan.result()
                samples += len(result.sizes)
                if len(result.spans) > 1 or samples > native.MAX_SAMPLES:
                    return None  # (several fragments, or more samples than written: as before)
                scans.append(result)
            except native.Unsupported as exc:
                log.debug("DASH from %s: served as an MP4 of its segments: %s", link.name, exc)
                return None
        return scans

    def _multirange(self, url: str) -> bool:
        """Whether a multi-range request is tried at ``url``'s origin (one that answered
        none is not asked again for a while)."""
        until = self._single.get(pacing.origin(url))
        return until is None or until <= self.clock()

    async def _gathered(
        self,
        link: Link,
        plan: mpd.Plan,
        limited: Callable[[float | None], None],
        at_once: int,
        asked: list[int],
    ) -> tuple[dict[tuple[int, int], bytes], str | None] | None:
        """The first ``native.PREFIX`` bytes of every media segment that is a byte range of
        one file - with the init segment when it is a range of the same file - asked for in
        multi-range requests (``RANGES_AT_ONCE`` ranges each, a few at once): each range's
        bytes (as many of them as the answer holds), and the file's strong ETag. None when
        the server answers no such request (``multipart/byteranges``) - its origin then
        keeps today's MP4 for a while (``_single``) - or the segments are of several
        files."""
        media = plan.media
        url = media[0].url
        if any(part.url != url for part in media):
            return None
        wanted: list[tuple[int, int]] = []
        init = plan.init
        same = init is not None and init.url == url and init.first is not None
        if init is not None and same and (init.size or 0) <= MAX_INIT_BYTES:
            # (A larger one is asked for on its own, bounded.)
            wanted.append((init.first or 0, init.last or 0))
        for part in media:
            assert part.first is not None and part.last is not None
            wanted.append((part.first, min(part.last, part.first + native.PREFIX - 1)))
        groups = [wanted[i : i + RANGES_AT_ONCE] for i in range(0, len(wanted), RANGES_AT_ONCE)]
        found: dict[tuple[int, int], bytes] = {}
        tags: set[str | None] = set()
        refused = False
        slots = anyio.Semaphore(max(1, min(PROBES_AT_ONCE, 2 * at_once)))

        failure: list[Exception] = []

        async def ask(group: list[tuple[int, int]]) -> None:
            nonlocal refused
            async with slots:
                if refused or failure:
                    return
                try:
                    asked[0] += 1
                    answer = await self._ranges(link, url, group, limited)
                except Exception as exc:  # (raised as itself, not as a group)
                    failure.append(exc)
                    return
                if answer is None:
                    refused = True
                    return
                found.update(answer[0])
                tags.add(answer[1])

        async with anyio.create_task_group() as group_of:
            for group in groups:
                group_of.start_soon(ask, group)
        if failure:
            raise failure[0]
        if refused or len(tags) > 1:
            if refused:
                origin = pacing.origin(url)
                self._single.pop(origin, None)
                self._single[origin] = self.clock() + WHOLE_SECONDS
                while len(self._single) > RANGE_ORIGINS:
                    self._single.popitem(last=False)
                log.info(
                    "DASH from %s: its segments are byte ranges of one file, and their server"
                    " answers no multi-range request: served as an MP4 of them",
                    link.name,
                )
            return None
        return found, next(iter(tags), None)

    async def _ranges(
        self,
        link: Link,
        url: str,
        wanted: list[tuple[int, int]],
        limited: Callable[[float | None], None],
    ) -> tuple[dict[tuple[int, int], bytes], str | None] | None:
        """One multi-range request (an audio opening, asked once more after an HTTP 5xx or
        a broken connection): the bytes of each range ``wanted`` (first and last byte), and
        the file's strong ETag - from a ``multipart/byteranges`` answer, or one range that
        holds them all. None: any other answer (closed unread)."""
        header = "bytes=" + ",".join(f"{first}-{last}" for first, last in wanted)
        bound = sum(last - first + 1 for first, last in wanted) + 256 * len(wanted) + 4096

        async def read(
            response: httpx.Response, begun: Callable[[], None]
        ) -> tuple[dict[tuple[int, int], bytes], str | None] | None:
            await _refused(response, limited)
            if response.status_code != 206:
                return None
            kind = response.headers.get("content-type", "")
            single = _RANGED.fullmatch(response.headers.get("content-range", "").strip())
            boundary = _BOUNDARY.search(kind)
            if single is None and (
                boundary is None or not kind.lower().startswith("multipart/byteranges")
            ):
                return None
            if single is not None:  # (one range that may hold them all)
                first, last = int(single[1]), int(single[2])
                if first > min(a for a, _ in wanted) or last < max(b for _, b in wanted):
                    return None
                if last - first + 1 > bound:
                    return None
            # (An answer this cannot use - too long, not parts, a range missing - is no
            # error of the add-on's: the request is an optimization, and today's MP4 needs
            # none. Refusals, rate limits and sign-ins were told above.)
            body = bytearray()
            async for chunk in response.aiter_bytes():
                begun()
                body += chunk
                if len(body) > bound:
                    return None
            try:
                parts = (
                    [(int(single[1]), bytes(body))]
                    if single is not None
                    else _byteranges(bytes(body), boundary[1].encode() if boundary else b"")
                )
            except DashError:
                return None
            out: dict[tuple[int, int], bytes] = {}
            for first, last in wanted:
                for start, data in parts:  # (a part may hold fewer bytes than asked for)
                    if start <= first < start + len(data):
                        out[(first, last)] = data[first - start : last - start + 1]
                        break
                else:
                    return None
            etag = response.headers.get("etag", "")
            return out, etag if _STRONG.fullmatch(etag) else None

        part = mpd.Part(url)
        try:
            return await self._ask(link, part, limited, read, ranges=header)
        except _Broken:
            pass
        try:
            return await self._ask(link, part, limited, read, ranges=header)
        except _Broken as exc:
            raise DashError("error", f"{exc}, asked twice") from None

    async def _range(
        self, link: Link, part: mpd.Part, limited: Callable[[float | None], None]
    ) -> tuple[int, bytes, int, str | None] | None:
        """A range of a media segment (asked for once more after an HTTP 5xx or a broken
        connection): where its bytes begin in the segment (or the file, for a byte range of
        one), the bytes, the segment's (or file's) size and its strong ETag; None when the
        answer tells no size (no range answered: closed unread)."""
        assert part.first is not None and part.last is not None
        start = part.first

        async def read(
            response: httpx.Response, begun: Callable[[], None]
        ) -> tuple[int, bytes, int, str | None] | None:
            await _refused(response, limited)
            found = _RANGED.fullmatch(response.headers.get("content-range", "").strip())
            if response.status_code != 206 or found is None:
                return None
            first, last, total = int(found[1]), int(found[2]), int(found[3])
            # (Fewer bytes than were asked for, from where they were: what the add-on has
            # of them - a segment's boxes before its audio is ready, say. The scan asks
            # for more when it needs them.)
            if total <= 0 or first != start or not first <= last <= min(part.last or 0, total - 1):
                raise DashError("error", "another range than the one asked for")
            data = bytearray()
            async for chunk in response.aiter_bytes():
                begun()
                data += chunk
                if len(data) > last - first + 1:
                    raise DashError("error", "an answer longer than the range asked for")
            if len(data) != last - first + 1:
                raise DashError("error", "an answer shorter than its range")
            etag = response.headers.get("etag", "")
            return first, bytes(data), total, etag if _STRONG.fullmatch(etag) else None

        try:
            found = await self._ask(link, part, limited, read)
        except _Broken:
            found = None
            try:
                found = await self._ask(link, part, limited, read)
            except _Broken as exc:
                raise DashError("error", f"{exc}, asked twice") from None
        return found

    def _kept(self, key: str) -> Joined | None:
        found = self._files.get(key)
        if found is not None:
            self._files.move_to_end(key)
            found.used = next(self._uses)
        return found

    def _keep(self, key: str, joined: Joined) -> None:
        joined.kept_at = self.clock()
        joined.used = next(self._uses)
        old = self._files.pop(key, None)
        if old is not None:
            self._retire(old)
        self._files[key] = joined
        self._evict(joined)

    def _evict(self, newest: Joined | Served | None) -> None:
        """Past the size, the least recently used go - joined files and files served at
        once alike; never the newest, one being read or fetched, or one just kept
        (``newest`` None: looked at again - when a file's last reader is done, and when a
        file just kept may go). Counted in the size: the files kept, the copies being
        made, and the files no longer kept that a reader still has."""
        kept: list[tuple[int, str, Joined | Stream]] = [
            *((j.used, k, j) for k, j in self._files.items()),
            *((s.used, k, s) for k, s in self._served.items()),
        ]
        total = sum(_held(item).size for _, _, item in kept) + self._reserved
        total += sum(left.size for left in self._leaving)
        last = _held(max(kept, key=lambda e: e[0])[2]) if kept and newest is None else newest
        now = self.clock()
        waiting: float | None = None
        for _, key, item in sorted(kept, key=lambda entry: entry[0]):
            if total <= self.max_bytes:
                break
            held = _held(item)
            if held is last:
                continue  # (the newest, or the one used last, stays whatever its size)
            since = (now if newest is None else newest.kept_at) - held.kept_at
            fresh = since < FRESH_SECONDS  # its waiters may not have it
            busy = isinstance(item, Stream) and (item.job is not None or item.file.filling)
            if fresh and not held.readers and not busy:
                left = FRESH_SECONDS - (now - held.kept_at)
                waiting = left if waiting is None else min(waiting, left)
            if held.readers or fresh or busy:
                continue
            total -= held.size
            if isinstance(item, Stream):
                self._drop(item)
            else:
                del self._files[key]
                self._retire(item)
        if waiting is not None and total > self.max_bytes:
            self._look_again(max(0.0, waiting))

    def _look_again(self, seconds: float) -> None:
        """The size is looked at again in ``seconds``: a file just kept, which stayed for
        the requests that waited for it, may go then - also when no request comes."""
        if self._recheck or self.spawn is None:
            return

        async def later() -> None:
            try:
                await anyio.sleep(seconds + 0.01)
            finally:
                self._recheck = False
            self._evict(None)

        self._recheck = True
        if self.spawn(later) is False:
            self._recheck = False

    def _retire(self, joined: Joined | Served) -> None:
        joined.gone = True
        if not joined.readers:
            joined.path.unlink(missing_ok=True)
        elif joined not in self._leaving:
            self._leaving.append(joined)  # (still there, and counted, until its readers end)

    def _done_reading(self, joined: Joined | Served) -> None:
        joined.readers -= 1
        if joined.gone and not joined.readers:
            joined.path.unlink(missing_ok=True)
            if joined in self._leaving:
                self._leaving.remove(joined)
        elif not joined.readers:
            self._evict(None)  # (what its readers kept past the size goes now)

    async def _run(
        self,
        job: _Job,
        link: Link,
        quality: tuple[str, str],
        at_once: int,
        seconds: float,
        tolerance: float,
        limited: Callable[[float | None], None],
        recipe: finalform.Recipe | None = None,
        not_size: Callable[[], Awaitable[int | None]] | None = None,
    ) -> None:
        try:
            # (Its requests at the add-on and its turn as urgent as the requests waiting.)
            with pacing.watched(job.waits), pacing.urgent(job.urgency):
                job.result = await self._join(
                    link,
                    quality,
                    at_once,
                    seconds,
                    tolerance,
                    job.scope,
                    limited,
                    on_fetched=job.fetched,
                    recipe=recipe,
                    not_size=not_size,
                )
        except DashError as exc:
            job.error = exc
        except OSError as exc:  # its files (a full disk): not the add-on's doing
            reason = exc.strerror or type(exc).__name__
            job.error = DashError("failed", f"cannot write the joined file ({reason})")
        except Exception as exc:  # a join must not break playback
            log.warning("DASH join from %s failed: %s", link.name, type(exc).__name__)
            job.error = DashError("error", f"unexpected {type(exc).__name__}")
        finally:
            if job.result is None and job.error is None:  # canceled (a stop)
                job.error = DashError("failed", "the join was stopped")
            if self._jobs.get(link.key) is job:
                del self._jobs[link.key]
            if job.error is not None and not job.urgency.waiting:  # (no request tells it)
                log.info(
                    "DASH join from %s ended after %.1fs without a file, no request waiting"
                    " for it: %s",
                    link.name,
                    anyio.current_time() - job.began,
                    job.error,
                )
            job.done.set()
            if job.release:
                job.release()

    async def _join(
        self,
        link: Link,
        quality: tuple[str, str],
        at_once: int,
        seconds: float,
        tolerance: float,
        scope: anyio.CancelScope,
        limited: Callable[[float | None], None],
        *,
        on_fetched: Callable[[], None] | None = None,
        recipe: finalform.Recipe | None = None,
        not_size: Callable[[], Awaitable[int | None]] | None = None,
    ) -> Joined:
        self.folder.mkdir(parents=True, exist_ok=True)
        name = uuid.uuid4().hex
        part = self.folder / f".{name}.part"
        out: Path | None = None
        try:
            with scope:
                # One of the few joins at once (the song being played does not wait).
                async with self._turns.turn():
                    began = self.clock()
                    data, address = await self._manifest(link, limited)
                    # An HLS playlist, by its first bytes (whatever the link said it is).
                    fetch = self._fetch_hls if hls.listed(data) else self._fetch_dash
                    got = await fetch(
                        link, data, address, quality, seconds, tolerance, part, at_once, limited
                    )
                    if on_fetched is not None:
                        on_fetched()
                    fetched = self.clock()
                    own: str | None = None  # (a native file's entity tag)
                    form: finalform.Prepared | None = None
                    made = None
                    if got.native is not None:
                        # Written as a native file of the segments, as a file served at
                        # once is: its bytes the same for the same segments and tags.
                        made = await self._native_join(got.native, part, name, recipe, not_size)
                    if made is not None:
                        out, length, form, content_type, own = made
                    else:
                        out, length, form, content_type = await self._remuxed(
                            got, part, name, quality, recipe, not_size
                        )
            if scope.cancelled_caught:  # its time ran out (the wait cap, every request's)
                waits = pacing.watching()
                held = waits.held(_MOMENT) if waits is not None else None
                if held is not None:
                    raise DashError("paced", held)
                raise DashError("timeout", "timeout while joining the segments")
            assert out is not None  # (the block ran to its end)
            if _short(length, seconds, tolerance):
                raise DashError("short", "a preview", seconds=length)
            size = out.stat().st_size
            if own is not None:
                etag = own
            else:
                etag = await anyio.to_thread.run_sync(_etag, out)
                if form is not None:
                    etag = _own(etag)
            kept = self.folder / f"{link.key[:24]}-{name}{out.suffix}"
            out.rename(kept)  # (whole, or not there at all)
            joined = Joined(kept, size, etag, content_type, length, form=form)
            self._keep(_form_key(link.key, recipe if form is not None else None), joined)
            log.debug(
                "%s from %s: static, %s, %d %s (%s), chose %s %dk, %d segment(s), %s,"
                " protection %s, join %.2fs, remux %.2fs, %d bytes",
                got.what,
                link.name,
                got.layout,
                len(got.offered),
                "representation(s)" if got.what == "DASH" else "variant(s)",
                ", ".join(got.offered),
                got.codec if got.kind is not None else out.suffix.lstrip("."),
                round((got.bandwidth or 0) / 1000),
                got.count,
                f"{got.seconds:.1f}s" if got.seconds else "no length given",
                got.protection,
                fetched - began,
                self.clock() - fetched,
                size,
            )
            return joined
        finally:
            part.unlink(missing_ok=True)
            if out is not None:
                out.unlink(missing_ok=True)  # (gone already when it was kept)

    async def _remuxed(
        self,
        got: _Fetched,
        part: Path,
        name: str,
        quality: tuple[str, str],
        recipe: finalform.Recipe | None,
        not_size: Callable[[], Awaitable[int | None]] | None,
    ) -> tuple[Path, float, finalform.Prepared | None, str]:
        """A join's audio copied out by ffmpeg beside its ``part``: its path, length, what
        the keep is told of it (None: no tags written) and its type."""
        inspected = mpd.Inspected()
        if got.demuxer == "mp4":
            inspected = await anyio.to_thread.run_sync(_inspect, part)
            if inspected.encrypted:
                raise DashError("unsupported", "encrypted audio")
        kind = got.kind or await self._probed_kind(
            part, got.demuxer, quality if got.unsure else None
        )
        suffix, content_type, _ = _OUTPUTS[kind]
        out = part.with_name(f".{name}{suffix}")
        try:
            return await self._remux_into(
                got, part, out, kind, inspected, content_type, recipe, not_size
            )
        except BaseException:  # (its file goes on any failure)
            with anyio.CancelScope(shield=True):
                await anyio.Path(out).unlink(missing_ok=True)
            raise

    async def _remux_into(
        self,
        got: _Fetched,
        part: Path,
        out: Path,
        kind: str,
        inspected: mpd.Inspected,
        content_type: str,
        recipe: finalform.Recipe | None,
        not_size: Callable[[], Awaitable[int | None]] | None,
    ) -> tuple[Path, float, finalform.Prepared | None, str]:
        suffix = out.suffix
        length = await self._remux(part, out, kind, inspected, got.demuxer)
        form: finalform.Prepared | None = None
        if recipe is not None and finalform.taggable(out):
            # In its final library form before anything is told of it: its size and tag
            # are those of the file clients are sent, and kept. (The silent placeholder's
            # size is asked for here, where the join's file is known to be FLAC - nothing
            # waited for it before.)
            avoid = None
            if not_size is not None and suffix == ".flac":
                avoid = await not_size()
            form = await anyio.to_thread.run_sync(finalform.tagged_whole, out, recipe, avoid)
            if form is None:  # (written to, perhaps: its audio copied out again)
                length = await self._remux(part, out, kind, inspected, got.demuxer)
        return out, length, form, content_type

    async def _native_join(
        self,
        joinable: _Joinable,
        part: Path,
        name: str,
        recipe: finalform.Recipe | None,
        not_size: Callable[[], Awaitable[int | None]] | None,
    ) -> tuple[Path, float, finalform.Prepared | None, str, str] | None:
        """A join's native file, written beside its ``part`` from it: its path, length,
        what the keep is told of it (None: no tags), its type and its entity tag - Shijhon's
        own, of its bytes, as every joined file's (a copy of it with other tags, made of its
        bytes, has the tag a join with those tags would give). None: the segments are not
        written as a native file after all (the remux copies them out); its file goes on any
        failure."""
        info = joinable.info
        avoid = None
        if recipe is not None and info.kind == "flac" and not_size is not None:
            avoid = await not_size()
        try:
            made = await anyio.to_thread.run_sync(
                partial(native.assemble, info, joinable.scans, recipe, not_size=avoid)
            )
        except native.Unsupported as exc:
            try:  # (its tags, perhaps: then they are written in a copy, or when kept)
                made = await anyio.to_thread.run_sync(native.assemble, info, joinable.scans, None)
            except native.Unsupported:
                log.debug("a DASH join is copied out by ffmpeg: %s", exc)
                return None
            log.info("a joined DASH file was written without its tags (%s)", exc)
        out = part.with_name(f".{name}{made.suffix}")
        try:
            await anyio.to_thread.run_sync(_write_native, part, out, made, joinable)
            read = await anyio.to_thread.run_sync(_length, out, made.kind)
            if read is None or read <= 0:  # (readable as the format it is)
                raise DashError("error", "no audio in the joined file")
            length = made.seconds  # (as long as it plays: its edit's, which a reader may not)
            tag = _own(await anyio.to_thread.run_sync(_etag, out))
        except BaseException:
            with anyio.CancelScope(shield=True):
                await anyio.Path(out).unlink(missing_ok=True)
            raise
        return out, length, made.form, made.content_type, tag

    async def _manifest(
        self, link: Link, limited: Callable[[float | None], None]
    ) -> tuple[bytes, str]:
        """The manifest's bytes, and its address after redirects (its parts' base)."""
        found: list[str] = []
        data = await self._limited_part(
            link, mpd.Part(link.url), limited, mpd.MAX_MANIFEST_BYTES, found,
            "a manifest over 1 MiB",
        )  # fmt: skip
        return data, found[0]

    async def _fetch_dash(
        self,
        link: Link,
        data: bytes,
        address: str,
        quality: tuple[str, str],
        seconds: float,
        tolerance: float,
        part: Path,
        at_once: int,
        limited: Callable[[float | None], None],
    ) -> _Fetched:
        """A DASH manifest's chosen representation, fetched into ``part``."""
        if self.dash_off is not None:
            raise DashError("failed", f"DASH is off ({self.dash_off})")
        try:
            plan = mpd.plan(data, address, quality)
        except mpd.OutOfRange as exc:
            raise DashError("range", str(exc)) from None
        except mpd.Unsupported as exc:
            raise DashError("unsupported", str(exc)) from None
        if plan.seconds is not None and _short(plan.seconds, seconds, tolerance):
            raise DashError("short", "a preview", seconds=plan.seconds)
        joinable = await self._fetch(link, plan, part, at_once, limited)
        return _Fetched(
            "DASH", "mp4", plan.kind, plan.codec, plan.bandwidth, plan.layout, plan.offered,
            len(plan.media), plan.seconds, native=joinable,
        )  # fmt: skip

    async def _fetch_hls(
        self,
        link: Link,
        data: bytes,
        address: str,
        quality: tuple[str, str],
        seconds: float,
        tolerance: float,
        part: Path,
        at_once: int,
        limited: Callable[[float | None], None],
    ) -> _Fetched:
        """An HLS playlist's segments (of the media playlist a master playlist's quality
        leads to), fetched into ``part`` - its initialization section first, decrypted when
        a key was in force where it was declared (with that key and the IV it states), the
        segments decrypted and without their ID3 timestamps - as a DASH manifest's are:
        every request (the playlists, the keys, the segments) through the add-on's client,
        its limits and the network policy, the link's headers for its own origin only. The
        playlists are read in a worker thread; no media playlist, key or segment is asked
        for without ffprobe. Its kind is left to the file (``_probed_kind``)."""
        self._probe_path()
        try:
            choice = await anyio.to_thread.run_sync(hls.chosen, data, address, quality)
            if choice is not None:  # a master playlist: the media playlist chosen
                found: list[str] = []
                data = await self._limited_part(
                    link, mpd.Part(choice.url), limited, hls.MAX_PLAYLIST_BYTES, found,
                    "a playlist over 1 MiB",
                )  # fmt: skip
                address = found[0]
            plan = await anyio.to_thread.run_sync(hls.plan, data, address)
        except mpd.OutOfRange as exc:
            raise DashError("range", str(exc)) from None
        except mpd.Unsupported as exc:
            raise DashError("unsupported", str(exc)) from None
        if _short(plan.seconds, seconds, tolerance):
            raise DashError("short", "a preview", seconds=plan.seconds)
        keys: dict[str, bytes] = {}
        locks: dict[str, anyio.Lock] = {}

        async def key_of(key: hls.Key) -> bytes:
            if key.url not in keys:
                async with locks.setdefault(key.url, anyio.Lock()):
                    if key.url not in keys:
                        keys[key.url] = await self._hls_key(link, key, limited)
            return keys[key.url]

        async def opened(data: bytes, key: hls.Key | None, sequence: int, what: str) -> bytes:
            if key is None:
                return data
            secret = await key_of(key)
            try:
                return hls.decrypted(data, secret, hls.iv_of(key, sequence))
            except ValueError:
                raise DashError("error", f"{what} that its key does not decrypt") from None

        async with await anyio.open_file(part, "wb") as out:
            written = 0
            if plan.init is not None:
                init = await self._retried(link, plan.init, limited, limit=MAX_INIT_BYTES)
                assert isinstance(init, bytes)
                if plan.init_key is not None:  # (its IV is stated)
                    sequence = plan.segments[0].sequence
                    init = await opened(init, plan.init_key, sequence, "an initialization section")
                shape = hls.container(init)
                if shape is None:
                    raise DashError("unsupported", "an initialization section Shijhon cannot read")
                if shape == "mp4" and (await anyio.to_thread.run_sync(mpd.inspect, init)).encrypted:
                    raise DashError("unsupported", "encrypted audio")
                await out.write(init)
                written = len(init)

            async def shaped(index: int, data: bytes) -> bytes:
                segment = plan.segments[index]
                data = await opened(data, segment.key, segment.sequence, "a segment")
                return data if plan.init is not None else hls.without_id3(data)

            parts = tuple(segment.part for segment in plan.segments)
            await self._segments(link, parts, out, at_once, limited, written, shaped)
        async with await anyio.open_file(part, "rb") as joined:
            head = await joined.read(512)
        demuxer = hls.container(head)
        if demuxer is None:
            raise DashError("unsupported", "segments of a format Shijhon does not know")
        offered = choice.offered if choice is not None else ()
        bandwidth = choice.offer.bandwidth if choice is not None else None
        codec = choice.offer.codec if choice is not None else "?"
        protection = "AES-128" if keys else "none"
        unsure = choice is not None and choice.offer.kind is None
        return _Fetched(
            "HLS", demuxer, None, codec, bandwidth, plan.layout, offered, len(plan.segments),
            plan.seconds, protection, unsure,
        )  # fmt: skip

    async def _hls_key(
        self, link: Link, key: hls.Key, limited: Callable[[float | None], None]
    ) -> bytes:
        """An AES-128 key: 16 bytes, from its ``data:`` address or asked for as the
        segments are."""
        try:
            inline = hls.inline_key(key.url)
        except mpd.Unsupported as exc:
            raise DashError("unsupported", str(exc)) from None
        if inline is not None:
            return inline
        data = await self._retried(link, mpd.Part(key.url), limited, limit=hls.KEY_BYTES)
        assert isinstance(data, bytes)
        if len(data) != hls.KEY_BYTES:
            raise DashError("error", "a key that is not 16 bytes")
        return data

    async def _limited_part(
        self,
        link: Link,
        part: mpd.Part,
        limited: Callable[[float | None], None],
        limit: int,
        seen: list[str],
        too_large: str,
    ) -> bytes:
        """A playlist or manifest: its bytes (its address after redirects told ``seen``)."""
        try:
            data = await self._part(
                link, part, limited, limit=limit, seen=seen, too_large=too_large
            )
        except _Broken as exc:  # (an HTTP 5xx, no connection: the add-on's error)
            raise DashError("error", str(exc)) from None
        assert isinstance(data, bytes)
        return data

    def _probe_path(self) -> str:
        """ffprobe (found beside ffmpeg the first time), or ``DashError``."""
        if not self.ffprobe:
            self.ffprobe = ffprobe_path(self.ffmpeg) or ""
        if not self.ffprobe:
            raise DashError("failed", "ffprobe was not found")
        return self.ffprobe

    async def _probed_kind(
        self, part: Path, demuxer: str, held_to: tuple[str, str] | None = None
    ) -> str:
        """The audio of joined segments as ffprobe reads it (a separate process reading only
        that local file, as ``demuxer``): what it is copied out as. ``held_to``: a quality
        range the audio's kind must be in (an offer that did not tell its codec), else
        ``DashError`` "range"."""
        args = [
            self._probe_path(), "-v", "error", "-protocol_whitelist", "file", "-f", demuxer,
            "-select_streams", "a:0", "-show_entries", "stream=codec_name",
            "-of", "default=noprint_wrappers=1:nokey=1", str(part),
        ]  # fmt: skip
        try:
            code, said = await _process(args, PROBE_SECONDS, read="stdout")
        except TimeoutError:  # (on this machine: not the add-on's error)
            raise DashError("failed", "reading the joined audio took too long") from None
        except OSError as exc:
            raise DashError(
                "failed", f"ffprobe could not be started ({type(exc).__name__})"
            ) from None
        codec = said.decode("utf-8", "replace").strip().splitlines()[:1]
        if code != 0 or not codec:
            raise DashError("error", "no audio in the joined segments")
        kind = _PROBED_KINDS.get(codec[0].strip().lower())
        if kind is None:
            shown = re.sub(r"[^a-z0-9_.-]", "", codec[0].lower())[:24]
            raise DashError("unsupported", f"audio Shijhon does not copy out ({shown})")
        if held_to is not None:
            low, high = held_to
            lossless = kind in mpd.LOSSLESS
            if (lossless and high != "lossless") or (not lossless and low == "lossless"):
                raise DashError(
                    "range", f"no quality in the chosen range ({low} to {high}; {kind})"
                )
        return kind

    async def _fetch(
        self,
        link: Link,
        plan: mpd.Plan,
        path: Path,
        at_once: int,
        limited: Callable[[float | None], None],
    ) -> _Joinable | None:
        """The init segment (checked first) and the media, in order, into ``path``. What a
        native file is made of them (``_Joinable``), or None: audio a native file is not
        written of (the remux copies it out)."""
        info: native.Init | None = None
        async with await anyio.open_file(path, "wb") as out:
            written = 0
            if plan.init is not None:
                init = await self._retried(link, plan.init, limited, limit=MAX_INIT_BYTES)
                assert isinstance(init, bytes)
                if (await anyio.to_thread.run_sync(mpd.inspect, init)).encrypted:
                    raise DashError("unsupported", "encrypted audio")
                await out.write(init)
                written = len(init)
                if plan.kind in native.OUTPUTS and not plan.whole:
                    with contextlib.suppress(native.Unsupported):
                        info = native.read_init(init, plan.kind)
            if plan.whole:
                await self._retried(
                    link, plan.media[0], limited, limit=MAX_FILE_BYTES - written, into=out
                )
                return None
            count = len(plan.media)
            scans: list[native.Scanned | None] = [None] * count
            tags: list[str | None] = [None] * count
            sizes = [0] * count

            budget = [native.MAX_SAMPLES]  # (samples a native file is written of, at most)

            async def scanned(index: int, data: bytes) -> bytes:
                sizes[index] = len(data)
                if info is not None and budget[0] >= 0:
                    first = 4 if info.kind == "mp3" and index == 0 else 0
                    with contextlib.suppress(native.Unsupported):
                        found = await anyio.to_thread.run_sync(_scan_whole, info, data, first)
                        budget[0] -= len(found.sizes)
                        if budget[0] >= 0:  # (past it: no more taken - copied out by ffmpeg)
                            scans[index] = found
                return data

            await self._segments(link, plan.media, out, at_once, limited, written, scanned, tags)
        if info is None or any(scan is None for scan in scans):
            return None
        return _Joinable(
            info, tuple(scan for scan in scans if scan is not None), tuple(tags), written,
            tuple(sizes),
        )  # fmt: skip

    async def _segments(
        self,
        link: Link,
        parts: tuple[mpd.Part, ...],
        out: AsyncFile[bytes],
        at_once: int,
        limited: Callable[[float | None], None],
        written: int,
        shape: Callable[[int, bytes], Awaitable[bytes]] | None = None,
        tags: list[str | None] | None = None,
    ) -> None:
        """``parts`` fetched ``at_once`` at a time (those fetched and not written yet
        included) and written in their order - each as ``shape`` makes it of its bytes
        (an HLS segment decrypted), when given; ``tags`` told each one's strong ETag."""
        ready = [anyio.Event() for _ in parts]
        got: dict[int, bytes] = {}
        failure: list[DashError] = []
        slots = anyio.Semaphore(at_once)

        async with anyio.create_task_group() as group:

            async def fetch(index: int) -> None:
                try:
                    told: list[str | None] = [None]
                    data = await self._retried(
                        link, parts[index], limited, limit=MAX_SEGMENT_BYTES, tag=told
                    )
                    assert isinstance(data, bytes)
                    if tags is not None:
                        tags[index] = told[0]
                    got[index] = data if shape is None else await shape(index, data)
                except DashError as exc:  # (raised as itself, not as a group)
                    failure.append(exc)
                    group.cancel_scope.cancel()
                finally:
                    ready[index].set()

            async def feed() -> None:
                for index in range(len(parts)):
                    await slots.acquire()
                    group.start_soon(fetch, index)

            group.start_soon(feed)
            for index in range(len(parts)):
                await ready[index].wait()
                if failure:
                    break
                data = got.pop(index)
                written += len(data)
                if written > MAX_FILE_BYTES:
                    failure.append(DashError("unsupported", "audio over the size limit"))
                    break
                await out.write(data)
                slots.release()
            group.cancel_scope.cancel()
        if failure:
            raise failure[0]

    async def _retried(
        self,
        link: Link,
        part: mpd.Part,
        limited: Callable[[float | None], None],
        *,
        limit: int,
        into: AsyncFile[bytes] | None = None,
        validator: str | None = None,
        tag: list[str | None] | None = None,
    ) -> bytes | int:
        """``_part``, asked for once more after an HTTP 5xx or a broken connection."""
        start = await into.tell() if into is not None else 0
        try:
            return await self._part(
                link, part, limited, limit=limit, into=into, validator=validator, tag=tag
            )
        except (_Broken, DashError) as exc:
            if isinstance(exc, DashError) and exc.kind != "changed":
                raise
            if into is not None:
                await into.seek(start)
                await into.truncate()
        try:
            return await self._part(
                link, part, limited, limit=limit, into=into, validator=validator, tag=tag
            )
        except _Broken as exc:
            raise DashError("error", f"{exc}, asked twice") from None

    async def _part(
        self,
        link: Link,
        part: mpd.Part,
        limited: Callable[[float | None], None],
        *,
        limit: int,
        into: AsyncFile[bytes] | None = None,
        validator: str | None = None,
        seen: list[str] | None = None,
        too_large: str = "a segment over the size limit",
        tag: list[str | None] | None = None,
    ) -> bytes | int:
        """One request of the join, its body read whole - into ``into`` when given (then
        its size). An audio opening at the add-on until its first bytes. ``seen``: told
        the address the answer came from; ``tag``: its strong ETag (or None)."""
        chunks: list[bytes] = []
        size = 0

        async def read(response: httpx.Response, begun: Callable[[], None]) -> None:
            nonlocal size
            await _check(response, part, limited)
            etag = response.headers.get("etag", "")
            if validator is not None and etag != validator:
                # (Another tag, or none where its first bytes came with one: not shown to be
                # the same segment.)
                raise DashError("changed", "a segment changed since its probe")
            if tag is not None:
                tag[0] = etag if _STRONG.fullmatch(etag) else None
            if seen is not None:
                seen.append(str(response.url))
            async for chunk in response.aiter_bytes():
                begun()  # its first bytes: the opening is over
                size += len(chunk)
                if size > limit:
                    raise DashError("unsupported", too_large)
                if into is not None:
                    await into.write(chunk)
                else:
                    chunks.append(chunk)

        await self._ask(link, part, limited, read)
        if size == 0:
            raise DashError("error", "an empty answer")
        if part.size is not None and size != part.size:
            raise DashError("error", "a part of another size than its range")
        return size if into is not None else b"".join(chunks)

    async def _ask(
        self,
        link: Link,
        part: mpd.Part,
        limited: Callable[[float | None], None],
        read: Callable[[httpx.Response, Callable[[], None]], Awaitable[_T]],
        *,
        ranges: str | None = None,
    ) -> _T:
        """One request of the add-on's, its answer read by ``read`` (given it and what to
        call at its first bytes): an audio opening at the add-on until then, through its
        client and limits; the link's headers for the link's own origin only. Its
        failures as ``DashError`` (``_Broken``: an HTTP 5xx or a broken connection)."""
        headers = httpx.Headers({"user-agent": USER_AGENT, "accept-encoding": "identity"})
        private: tuple[str, ...] = ()
        if pacing.origin(part.url) == pacing.origin(link.url):  # the link's headers: there only
            headers.update(link.headers)
            headers["accept-encoding"] = "identity"
            private = tuple(link.headers)
        if part.first is not None:
            headers["range"] = f"bytes={part.first}-{part.last}"
        if ranges is not None:  # (several at once: ``_ranges``)
            headers["range"] = ranges
        pace = link.pace

        async def hop(url: httpx.URL) -> None:
            if pace is not None and (left := pace.audio_blocked) > 0:
                raise pacing.Blocked(left)

        ended: Callable[[], None] | None = None

        def begun() -> None:
            nonlocal ended
            if ended is not None:
                ended()
                ended = None

        try:
            if pace is not None:
                ended = await pace.open()
            request = link.http.build_request("GET", part.url, headers=headers)
            response = await pacing.send(link.http, request, turn=hop, private=private)
            try:
                return await read(response, begun)
            finally:
                await response.aclose()
        except DashError as exc:
            if exc.kind == "sign_in" and link.signed_out is not None:
                link.signed_out(exc.url)
            raise
        except pacing.Blocked:
            raise DashError("cooling", pacing.BLOCKED) from None
        except httpx.HTTPError as exc:
            if denied(exc):
                raise DashError("denied", "not allowed by the network policy") from None
            if isinstance(exc, httpx.TimeoutException) and not isinstance(
                exc, httpx.ConnectTimeout
            ):  # slow, not failing (as for a direct link)
                raise DashError("timeout", type(exc).__name__) from None
            if isinstance(exc, httpx.TransportError):  # no connection, or one that broke
                raise _Broken(type(exc).__name__) from None
            raise DashError("error", type(exc).__name__) from None
        except (RuntimeError, ValueError) as exc:  # a closed client, a malformed address
            raise DashError("failed", type(exc).__name__) from None
        finally:
            begun()

    async def _remux(
        self, part: Path, out: Path, kind: str, inspected: mpd.Inspected, demuxer: str = "mp4"
    ) -> float:
        return await _remux(self.ffmpeg, part, out, kind, inspected, demuxer)


async def copy_out(ffmpeg: str, source: Path, out: Path, kind: str) -> float:
    """A fragmented MP4 (``source``, read whole: a DASH file served at once, or a file an
    add-on's link gave) - its audio of ``kind`` copied as it is into ``out``, as a join's
    is: a native FLAC, an MP3, or a fast-start M4A (AAC, ALAC; "mp4": any other audio),
    whose length tag readers read. Its length (seconds). Raises ``DashError``."""
    inspected = await anyio.to_thread.run_sync(_inspect, source)
    if inspected.encrypted:
        raise DashError("unsupported", "encrypted audio")
    if kind not in _OUTPUTS:
        raise DashError("unsupported", "audio of another kind")
    return await _remux(ffmpeg, source, out, kind, inspected)


async def _remux(
    ffmpeg: str,
    part: Path,
    out: Path,
    kind: str,
    inspected: mpd.Inspected,
    demuxer: str = "mp4",
) -> float:
    """The joined audio's (``kind``: a fragmented MP4's, or as ``demuxer`` reads it -
    MPEG-TS, ADTS, MP3, AC-3, an HLS playlist's), copied as it is into ``out``: a native
    FLAC, an MP3, a fast-start M4A, or an Ogg Opus. A FLAC copied out of MP4 fragments
    gets its total samples from them. Its length (seconds), read back."""
    flac = kind == "flac" and demuxer == "mp4"
    args = [
        ffmpeg, "-nostdin", "-hide_banner", "-v", "error", "-xerror",
        # Local input only, read as ``demuxer`` whatever its bytes say.
        "-protocol_whitelist", "file", "-f", demuxer, "-i", str(part),
        "-map", "0:a:0", "-c", "copy", "-map_metadata", "-1", "-fflags", "+bitexact",
        *_OUTPUTS[kind][2],
        "-y", str(out),
    ]  # fmt: skip
    try:
        code, said = await _process(args, REMUX_SECONDS)
    except TimeoutError:  # (on this machine: not the add-on's error)
        raise DashError("failed", "the remux took too long") from None
    except OSError as exc:
        raise DashError("failed", f"ffmpeg could not be started ({type(exc).__name__})") from None
    if code != 0:
        last = said.decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
        log.debug("remux of joined audio failed (exit %d): %s", code, last[0][:200])
        raise DashError("error", "the audio could not be remuxed")
    if flac:
        await anyio.to_thread.run_sync(_count_samples, out, inspected)
    length = await anyio.to_thread.run_sync(_length, out, kind)
    if length is None or length <= 0:
        raise DashError("error", "no audio after the remux")
    return length


class _Reader(httpx.AsyncByteStream):
    def __init__(self, dash: Dash, joined: Joined | Served, first: int, last: int) -> None:
        self._dash, self._joined = dash, joined
        self._first, self._last = first, last
        self._open = True
        joined.readers += 1

    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            left = self._last - self._first + 1
            async with await anyio.open_file(self._joined.path, "rb") as source:
                await source.seek(self._first)
                while left > 0:
                    chunk = await source.read(min(256 * 1024, left))
                    if not chunk:
                        break
                    left -= len(chunk)
                    yield chunk
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        if self._open:
            self._open = False
            self._dash._done_reading(self._joined)


class _StreamReader(httpx.AsyncByteStream):
    def __init__(
        self, dash: Dash, stream: Stream, first: int, last: int, urgency: pacing.Urgency
    ) -> None:
        self._dash, self._stream = dash, stream
        self._first, self._last = first, last
        self._urgency = urgency  # the request's (its body is read after it returned)
        self._open = True
        self._release = stream.link.lease.retain() if stream.link.lease else None
        stream.file.readers += 1

    async def __aiter__(self) -> AsyncIterator[bytes]:
        stream = self._stream

        async def wait(index: int) -> None:
            await self._dash._segment_at(stream, index, self._urgency)

        try:
            async for chunk in stream.file.chunks(self._first, self._last, wait):
                yield chunk
        except OSError as exc:  # (its file: as a source's broken answer)
            reason = type(exc).__name__
            raise httpx.ReadError(f"the DASH file could not be read ({reason})") from None
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        if self._open:
            self._open = False
            self._dash._done_reading(self._stream.file)
            if self._release:
                self._release()


def _held(item: Joined | Stream) -> Joined | Served:
    return item.file if isinstance(item, Stream) else item


def _background(
    work: Callable[[], Coroutine[Any, Any, None]],
) -> Callable[[], Coroutine[Any, Any, None]]:
    """Work of a join in the background: its requests have the add-on clients' own
    timeouts, not the longer time of the play that began it (``pacing.lasting``)."""

    async def run() -> None:
        with pacing.lasting(None):
            await work()

    return run


async def _probed(
    response: httpx.Response, begun: Callable[[], None], limited: Callable[[float | None], None]
) -> Probe | None:
    """A probe's answer (one byte asked for): the segment's size and strong ETag, or None
    when it tells no size (the whole segment, 200: no range answered)."""
    await _refused(response, limited)
    found = _PROBED.fullmatch(response.headers.get("content-range", "").strip())
    if response.status_code != 206 or found is None:
        return None  # (no range answered, or not this one: closed unread)
    read = 0
    async for chunk in response.aiter_bytes():
        begun()
        read += len(chunk)
        if read > MAX_PROBE_BYTES:
            raise DashError("error", "an answer longer than the byte asked for")
    size = int(found[1])
    if size <= 0:
        return None
    etag = response.headers.get("etag", "")
    return Probe(size, etag if _STRONG.fullmatch(etag) else None)


async def _refused(response: httpx.Response, limited: Callable[[float | None], None]) -> None:
    """An answer that is no audio: an expired link, "too many requests", an error - or
    that the add-on's operator must sign in again (a 503 that says so: its small body is
    read)."""
    status = response.status_code
    if status in (403, 410, 412):
        raise DashError("expired", f"HTTP {status}", status=status)
    if status == 429:
        limited(pacing.retry_after(response.headers.get("retry-after")))
        raise DashError("rate_limited", "rate limited")
    if status == 503 and (signed_out := await sign_in_needed(response)) is not None:
        raise DashError("sign_in", NEEDS_SIGN_IN, url=signed_out.url)
    if status >= 500:
        raise _Broken(f"HTTP {status}")


async def _check(
    response: httpx.Response, part: mpd.Part, limited: Callable[[float | None], None]
) -> None:
    await _refused(response, limited)
    status = response.status_code
    if part.first is None:
        if status != 200:
            raise DashError("failed", f"HTTP {status}")
        return
    span = f"bytes {part.first}-{part.last}/"
    if status != 206 or not response.headers.get("content-range", "").startswith(span):
        raise DashError("failed", f"HTTP {status}, not the byte range asked for")


def _learned(largest: int) -> int:
    """The first range of a media segment once the first ones were scanned: twice the most
    that one of those needed, rounded up to a power of two (a later ``moof``, the last one
    longer, needs a second range only rarely)."""
    return min(MAX_SCAN_BYTES, max(512, 1 << max(0, 2 * largest - 1).bit_length()))


def _byteranges(body: bytes, boundary: bytes) -> list[tuple[int, bytes]]:
    """The parts of a ``multipart/byteranges`` body: where each begins in the file, and
    its bytes (read by the length its ``Content-Range`` states, whatever they hold).
    Raises ``DashError`` for a body that is not one."""
    out: list[tuple[int, bytes]] = []
    delimiter = b"--" + boundary
    at = body.find(delimiter)
    while at >= 0:
        at += len(delimiter)
        if body[at : at + 2] == b"--":
            return out
        ends = body.find(b"\r\n\r\n", at)
        if ends < 0:
            break
        found = None
        for line in body[at:ends].split(b"\r\n"):
            name, _, value = line.partition(b":")
            if name.strip().lower() == b"content-range":
                found = _RANGED.fullmatch(value.strip().decode("latin-1"))
        if found is None:
            break
        first, last = int(found[1]), int(found[2])
        start = ends + 4
        if last < first or start + last - first + 1 > len(body):
            break
        out.append((first, body[start : start + last - first + 1]))
        at = body.find(delimiter, start + last - first + 1)
    raise DashError("error", "a multi-range answer that is not one")


def _short(length: float, wanted: float, tolerance: float) -> bool:
    """Shorter than the catalog's length by more than the tolerance: a preview."""
    return tolerance > 0 and wanted > 0 and length < wanted - tolerance


async def _process(args: list[str], seconds: float, read: str = "stderr") -> tuple[int, bytes]:
    """Run ``args`` (no input, and one output read: its messages, or with ``read``
    "stdout" what it writes there); killed when its ``seconds`` run out or the caller is
    canceled. (exit status, the last 4 KiB read)."""
    stdout = subprocess.PIPE if read == "stdout" else subprocess.DEVNULL
    stderr = subprocess.DEVNULL if read == "stdout" else subprocess.PIPE
    process = await anyio.open_process(args, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr)
    said = b""
    try:
        with anyio.fail_after(seconds):
            pipe = process.stdout if read == "stdout" else process.stderr
            assert pipe is not None
            async for chunk in pipe:
                said = (said + chunk)[-4096:]
            code = await process.wait()
    except BaseException:
        with contextlib.suppress(ProcessLookupError):  # (it had ended meanwhile)
            process.kill()
        with anyio.CancelScope(shield=True):
            await process.wait()
            await process.aclose()
        raise
    await process.aclose()
    return code, said


def _scan_whole(info: native.Init, data: bytes, first: int) -> native.Scanned:
    """What a whole media segment tells for a native file, as a scan of its first bytes
    would (``first``: its audio's first bytes kept - an MP3's first frame header)."""
    scan = native.Scan(info, prefix=max(16, len(data)), first=first)
    scan.feed(0, data, len(data))
    return scan.result()


def _write_native(part: Path, out: Path, made: native.Native, joinable: _Joinable) -> None:
    """A native file written of a join's file (its init segment, then its segments): the
    head, then each segment's audio."""
    with part.open("rb") as source, out.open("wb") as target:
        target.write(made.head)
        at = joinable.offset
        for size, spans in zip(joinable.sizes, made.spans, strict=True):
            for begin, end in spans:
                source.seek(at + begin)
                left = end - begin
                while left > 0:
                    chunk = source.read(min(1 << 20, left))
                    if not chunk:
                        raise OSError("the joined file is shorter than its segments")
                    target.write(chunk)
                    left -= len(chunk)
            at += size


def _read_span(path: Path, at: int, size: int) -> bytes:
    with path.open("rb") as source:
        source.seek(at)
        return source.read(size)


def _inspect(path: Path) -> mpd.Inspected:
    with path.open("rb") as source:
        return mpd.inspect(source)


def _count_samples(path: Path, inspected: mpd.Inspected) -> None:
    """A FLAC copied out of MP4 fragments says nothing of its length (STREAMINFO's total
    samples 0: no length for tag readers, Navidrome's included): the count from the
    fragments' durations is written in."""
    with path.open("r+b") as flac:
        head = flac.read(26)
        found = mpd.flac_samples(head)
        if found is None:
            raise DashError("error", "no FLAC after the remux")
        rate, _ = found  # (a count it states is a claim: the fragments joined are the audio)
        if not rate or not inspected.timescale or not inspected.units:
            return
        flac.seek(0)
        flac.write(mpd.with_samples(head, round(inspected.units * rate / inspected.timescale)))


def _length(path: Path, kind: str) -> float | None:
    try:
        audio = mutagen.File(path)
    except mutagen.MutagenError:
        return None
    wanted = {"flac": FLAC, "mp3": MP3, "opus": OggOpus}.get(kind, MP4)
    # (A file without tags is falsy: only None is no audio.)
    if audio is None or not isinstance(audio, wanted):
        return None
    return float(audio.info.length)


def _etag(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    return f'"{digest.hexdigest()[:32]}"'


def _own(etag: str) -> str:
    """The entity tag of a file in final form: marked as one Shijhon made itself, like a
    direct link's (``delivery/conditions.OWN``) - a request that names one of a file no
    longer kept is the library's, not looked for at the add-ons."""
    return f'"sf-{etag[1:]}'


def _form_key(key: str, recipe: finalform.Recipe | None) -> str:
    """What a link's file with ``recipe``'s tags is kept under (None: without tags)."""
    if recipe is None:
        return key
    return f"{key}#{hashlib.sha256(recipe.tags.encode()).hexdigest()[:24]}"


def link_key(
    base: str, settings: Mapping[str, str], track_id: str, quality: tuple[str, str]
) -> str:
    """The key of an add-on's track in a quality range: the add-on (its address and
    settings, which may choose what it serves) and its track ID - not the link, which
    changes."""
    parts = [base, *(f"{k}={v}" for k, v in sorted(settings.items())), track_id, *quality]
    return hashlib.sha256("\n".join(parts).encode("utf-8", "surrogatepass")).hexdigest()

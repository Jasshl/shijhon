"""The values a play is made of, shared by the deliverer's parts (``delivery/playback.py``):
the track asked for, its link (``Pin``) and what is known of its file, an opened
answer, the request's context, and the settings.
"""

from __future__ import annotations

import logging
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable
from contextvars import ContextVar
from dataclasses import InitVar, dataclass, field, replace
from typing import TYPE_CHECKING, Any

import anyio
import httpx

from shijhon.delivery import conditions, hls
from shijhon.delivery.addon import AddonError, StreamInfo, Wanted
from shijhon.delivery.dash import CapacityLease
from shijhon.delivery.formed import Final
from shijhon.delivery.sources import Source
from shijhon.delivery.traces import Routing, Trace, _step

if TYPE_CHECKING:
    from shijhon.delivery.retain import Capture


_BULK_LEASE: ContextVar[CapacityLease | None] = ContextVar("bulk_upstream_lease", default=None)
_BULK_REUSE: ContextVar[bool] = ContextVar("bulk_existing_dash_job", default=False)
_LIBRARY_ACQUISITION: ContextVar[bool] = ContextVar("library_acquisition", default=False)
# When a client's request reached Shijhon (anyio's clock): the time the tags of a catalog
# song still being computed are waited for runs from here, through its link's resolution.
_TAGS_FROM: ContextVar[float | None] = ContextVar("shijhon_tags_from", default=None)
# A request's own test of the audio it opens, by its format and bitrate (``Deliverer.open``'s
# ``accept``): None when it will do, else why not.
Accept = Callable[[str | None, int | None], str | None]
_ACCEPT: ContextVar[Accept | None] = ContextVar("shijhon_accept", default=None)
# Whether the audio opened may go to a client (not a probe, warm-ahead or a fetch for the
# library): its bytes are captured for ``Deliverer.retention`` until it is known.
_KEEPS: ContextVar[bool] = ContextVar("shijhon_keeps", default=False)
# The request is for a listener waiting for the audio (not a download, nor a fetch for the
# library): its add-ons may race.
_WAITED: ContextVar[bool] = ContextVar("shijhon_waited", default=False)
# An attempt in a play's race: its answer is not yet the play's file (``_learned``) - the
# race's winner's is, once it has won; a loser's answer, refused or stopped, never is.
_RACING: ContextVar[bool] = ContextVar("shijhon_racing", default=False)
# The request is served the song's audio in its final library form
# (``delivery/finalform.py``): the placeholder's tags (its row's JSON) and its silent
# file's path - for a placeholder's audio that goes to a client or is opened for one (a
# play, a probe, warm-ahead); None for everything else (a fetch for the library, a
# download, a song without a placeholder), which gets the add-on's file as it is.
_FINAL: ContextVar[tuple[str | None, str | None, Coming | None] | None] = ContextVar(
    "shijhon_final", default=None
)

# The deliverer's parts log under one name, as when they were one module.
log = logging.getLogger("shijhon.delivery.playback")

DASH_KEPT = "shijhon.dash_kept"  # a DASH answer's extension: the kept file it is read from
# An answer in final form, in the output's own coordinates: what it is (``Final``), and the
# add-on's file it is made of - its size and strong ETag, which the link is held to.
FINAL = "shijhon.final"
# With an answer in final form from the file's start: what reads the add-on's own first
# bytes for the checks of its audio (``formed.Reads.peek``).
SOURCE_HEAD = "shijhon.source_head"
# ... and what gives the add-on's own answer whole, as it sent it (``formed.Reads.raw``).
SOURCE_RAW = "shijhon.source_raw"
# With an answer in final form of a size not told: whether the add-on's own answer tells
# its end by its framing (``Retention.formed``).
FRAMED = "shijhon.framed"
SOURCE = "shijhon.source"
# An answer's extension: its first bytes were read (``_sniffed``) and are (True) or are
# not (False) an HLS playlist's.
PLAYLIST = "shijhon.playlist"
# Content types of an answer that may be a playlist under another name: its first bytes
# are read (an audio type never is).
_UNTOLD = frozenset({"", "application/octet-stream", "binary/octet-stream"})
SNIFFED = 64  # first bytes read, at least (a playlist's start, past a byte order mark)
# With an answer in final form: its request's new links (``Opened.relinked``).
RELINKED = "shijhon.relinked"


# A download-first fetch's routing: the sources it does not use (``Deliverer.open``'s
# ``download``, ``not_for_downloads``), in their order - each with why, for its failures.
_NOT_FOR_DOWNLOAD: ContextVar[tuple[tuple[int, str], ...]] = ContextVar(
    "shijhon_not_for_download", default=()
)


def _left_out() -> frozenset[int]:
    """The sources the download-first fetch under way does not use (none: no such fetch)."""
    return frozenset(source_id for source_id, _ in _NOT_FOR_DOWNLOAD.get())


@dataclass(frozen=True)
class Track:
    """A track to deliver. ``song_id`` keys its routing and pin: the native song ID, or the
    catalog track (``ref``) for a song played before it is in the library."""

    song_id: str
    isrc: str | None
    title: str
    artist: str
    duration_ms: int
    ref: str | None = None  # the catalog track, e.g. "demo:123"
    release: str | None = None  # its catalog release
    disc: int = 1
    number: int = 0
    version: str | None = None  # "clean" or "explicit", when the catalog says
    # A placeholder's tags (its row's JSON) and its silent file (library-relative): what
    # its audio is served in final form with (``delivery/finalform.py``); None: no
    # placeholder - a catalog song before its commit, an owned song.
    tags: str | None = field(default=None, compare=False, repr=False)
    placeholder: str | None = field(default=None, compare=False, repr=False)
    # A catalog song played before its commit: the tags its placeholder will have, being
    # computed beside its play (``Coming``).
    coming: Coming | None = field(default=None, compare=False, repr=False)
    # The catalog track to ask its own add-on for by its ID, for a track that is not
    # known by it (``ref`` None): a diagnostic play of a catalog song under a name of its
    # own, so that it shares no link, file, record of plays or record of an add-on's
    # misses (``_recording``) with listeners' plays.
    own: str | None = None

    @property
    def wanted(self) -> Wanted:
        return Wanted(self.isrc, self.title, self.artist, self.duration_ms, self.version)

    @property
    def key(self) -> str:
        """The same recording before and after its commit."""
        return self.ref or self.song_id


class Coming:
    """The tags a catalog song's placeholder will have, for a play that begins before its
    commit: computed beside the play (``start``: in the background, at once), and asked
    for by the play's requests (``tags``) - each waits for them only so long."""

    def __init__(self, work: Callable[[], Awaitable[str | None]]) -> None:
        self._work = work
        self._done = anyio.Event()
        self._started = False
        self.value: str | None = None
        self.why: str | None = None  # (why there are none)

    def start(self, background: Callable[[Callable[[], Awaitable[Any]]], None]) -> None:
        """Begin computing them, in the background."""
        if not self._started:
            self._started = True
            background(self._run)

    async def _run(self) -> None:
        try:
            self.value = await self._work()
            if self.value is None:
                self.why = "no tags for it (another album's, or not on its release)"
        except Exception as exc:  # (the catalog failed: none)
            self.why = f"its tags could not be computed ({type(exc).__name__})"
        finally:
            self._done.set()

    async def tags(self, wait: float) -> str | None:
        """The tags, once computed within ``wait`` seconds; None: not (yet) to be had."""
        if not self._started:  # (no background to begin them in: begun here)
            self._started = True
            with anyio.move_on_after(wait):
                await self._run()
        with anyio.move_on_after(wait):
            await self._done.wait()
        if not self._done.is_set():
            self.why = self.why or f"its tags were not computed within {wait:g}s"
        return self.value if self._done.is_set() else None


@dataclass
class Pin:
    song_id: str
    source: Source
    track_id: str
    info: StreamInfo
    created: float
    etag: str | None = None
    size: int | None = None
    content_type: str | None = None
    # By its step's time: when its first byte must have arrived, and when it would have
    # without a client's wait cap.
    first_byte_by: float | None = None
    own_by: float | None = None
    # How long its lookup and its link took (for the routing trace).
    lookup_seconds: float = 0.0
    link_seconds: float = 0.0
    # Its source's stats: counted once per link (requests may share a pin).
    delivered: bool = False  # its audio answered: the source's success
    failed: bool = False  # a new link that did not work: the source's failure
    # The routing that found it: another request that waited for it uses its first byte
    # with a budget of its own, not what the wait left of its own.
    by: Trace | None = None
    # The audio's length (seconds) as its first bytes tell, once read; ``checked``: read
    # (or found not to be readable), so later requests do not read it again.
    length: float | None = None
    checked: bool = False
    wrong: str | None = None  # read and rejected: another recording (why)
    # Its format as Navidrome names a file of it, and its bitrate (kbit/s) as Navidrome reads
    # it, when its first bytes tell.
    kind: str | None = None
    kbps: int | None = None
    errored: bool = False  # its error counted toward the source's cooldown (once a link)
    # What its check had said when it was tried, and how long its lookup meanwhile took
    # before its attempt (its attempt's record).
    answer: str = "-"
    looked_before: float = 0.0
    waited: float = 0.0  # seconds its lookup and link waited at the add-on's limits
    seconds: float = 0.0  # the catalog's length of the song it was found for
    # A DASH link served at once: what its audio is copied out as for the library, and its
    # length as its index tells it (an MP4 of fragments tells none in its first bytes).
    remux: str | None = None
    told: float | None = None
    cached: bool = False  # a ready-only variant: choose from the audio actually cached
    # A link a play's race published before its audio (``Deliverer._race``): the scopes of
    # the requests of others that wait on it, canceled when the race goes on without it
    # (``gone``) - another add-on's audio came first, or it failed.
    watchers: list[anyio.CancelScope] | None = field(default=None, repr=False, compare=False)
    gone: bool = False
    won: bool = False  # its race chose it: its audio came first
    head: bytes | None = None  # its first bytes, once an answer from its start told them
    # Its file's first bytes as read by a request of their own (``_read_start``), for
    # continuing plays without a strong ETag: each compares them with its own (None: not
    # read yet, or the read failed).
    start_read: bytes | None = None
    # Whether its link's file is an HLS playlist, once its first bytes told (a link of a
    # generic content type: ``_sniffed``, ``_undecided``); None: not known.
    listed: bool | None = None
    # The final form its file is served in to clients: one for the link (``form``, a
    # ``formed.Form``), with the tags of the first client's request on it - decided then,
    # before anything is waited for, and planned once for all its requests. ``final``: what
    # its first answer in it named the output; ``plain``: its file is not planned
    # (``finalform.Unplanned``), and served as it is. ``forms``: those of plays that began
    # with other tags (on a link before this one), by their tags. ``size`` and ``etag``
    # above stay the add-on's file's own: what the link is asked for and held to.
    final: Final | None = None
    plain: bool = False
    form: Any = field(default=None, repr=False, compare=False)
    forms: dict[tuple[str, int | None], Any] = field(
        default_factory=dict, repr=False, compare=False
    )
    # Held while a new link is asked for in place of this one (``Deliverer._formed``).
    relinking: Any = field(default=None, repr=False, compare=False)


@dataclass
class Opened:
    status: int
    headers: list[tuple[bytes, bytes]]
    body: AsyncIterator[bytes] | None
    close: Callable[[], Awaitable[None]]
    source: str = ""
    length: float | None = None  # the audio's length, when its first bytes told it
    kind: str | None = None  # its format and bitrate, when they told them
    kbps: int | None = None
    # Seconds the request's attempt waited at the add-on's limits - for the link too,
    # when this request found it: not the add-on's time.
    waited: float = 0.0
    # A DASH link's file served at once (an MP4 of its segments): its audio is copied out
    # as this ("flac", "aac", "alac", "mp3") for the library (``Dash.copied_out``).
    remux: str | None = None
    # Its bytes as they come from the add-on, kept once it goes to a client
    # (``delivery/retain.py``: ``accept``); None: not kept.
    capture: Capture | None = None
    # The link it came by (None: not from an add-on's link - from the audio held of it).
    pin: Pin | None = None
    # The file it is of, when it came from the audio held of a play Shijhon did not know
    # (found by what is known of the song's file): a play it begins goes on with it.
    file: PlayFile | None = None
    # The final form it is in (None: the add-on's file as it is).
    final: Final | None = None
    # For an answer in final form from the file's start: the add-on's own first bytes
    # (``formed.Reads.peek``), which the checks of its audio read - never the output's.
    peek: Callable[..., Awaitable[tuple[bytes, bool, int | None]]] | None = field(
        default=None, repr=False
    )
    # ... and the add-on's own answer whole, as it sent it (``Deliverer.as_received``).
    raw: Callable[[], AsyncIterator[bytes] | None] | None = field(default=None, repr=False)
    # A play's first answer: its entry in Recent starts, which what happens later in the
    # play is noted on (``Interceptor._follow``).
    routing: Routing | None = field(default=None, repr=False)
    # An answer in final form: its request's new links (``Deliverer._formed``: those it
    # asked for, those its answers came by) - a later answer by a link renewed in place.
    relinked: list[int] | None = field(default=None, repr=False)


@dataclass(eq=False)
class PlayFile:
    """The file a listener's play is of: the link its first answer came by (what it tells
    of the file, also its first bytes once they came; None: a play found again from the
    audio held of it, ``fixed`` what was known of that file), the file Shijhon holds that
    the answer filled (``retain.Representation``; None: none) and the DASH file it was read
    from (``dash.Joined`` or ``segmented.Served``; None: none). A later range of the play is
    held to it - not to the file another listener's play is of - and so is its start asked
    again (``Interceptor._again``)."""

    pin: Pin | None
    representation: Any = None
    dash_file: InitVar[Any] = None
    fixed: Known | None = None
    # The final form the play's first answer was in (None: the add-on's file as it is):
    # its later answers are in the same, whatever the link serves others.
    final: Final | None = None
    # (A weak reference: a file no longer kept is not held in memory by plays' records.)
    _dash: Any = field(default=None, init=False, repr=False)

    def __post_init__(self, dash_file: Any) -> None:
        self._dash = weakref.ref(dash_file) if dash_file is not None else None

    @property
    def dash(self) -> Any:
        """The DASH file the play was read from, while it is still in memory; or None."""
        return self._dash() if self._dash is not None else None

    @property
    def known(self) -> Known:
        if self.pin is not None:
            return replace(known_of(self.pin), final=self.final, plain=self.final is None)
        assert self.fixed is not None
        return self.fixed


# The play a request belongs to, when the interceptor knows it (``Deliverer.open``).
_PLAY: ContextVar[PlayFile | None] = ContextVar("shijhon_play", default=None)


@dataclass(frozen=True)
class Known:
    """The representation a song was last played from (size, strong ETag), and the source
    and add-on track ID it came from."""

    size: int | None
    etag: str | None
    source_id: int
    track_id: str
    kind: str | None = None  # its format and bitrate, when its first bytes told
    kbps: int | None = None
    link: str | None = None  # the link it was played from
    content_type: str | None = None
    # Its first bytes (``HEAD_BYTES``), when an answer from its start was read: a file
    # without a strong ETag is told apart from another of the same size by them.
    head: bytes | None = None
    # The final form it was served in (the output: its size, its tag, its tags), or
    # ``plain``: as the add-on's file is. Neither: not served to a client yet. ``size``
    # and ``etag`` above are the add-on's file's own in every case.
    final: Final | None = None
    plain: bool = False

    @property
    def tag(self) -> str | None:
        """The strong entity tag clients were given with it."""
        return self.final.etag if self.final is not None else self.etag

    @property
    def length(self) -> int | None:
        """Its size as clients were served it."""
        return self.final.total if self.final is not None else self.size


@dataclass
class PlaybackSettings:
    # Only this configured catalog may use its confirmed, declared item IDs directly.
    catalog_addon: str = ""
    catalog_identity: str = ""
    # A new step's time (when the next step joins a play's start), and an add-on's time
    # for a download, for an add-on without its own (``Source.step_seconds``, ``budget``).
    budget_seconds: float = 9.0
    pin_ttl_seconds: float = 1800.0
    cooldown_seconds: float = 30.0
    seek_timeout_seconds: float = 15.0
    # Ask the add-ons that can tell whether they have the song ready: one that has takes
    # over after ready_handover_seconds without audio (0: it goes first), one that has not
    # goes last.
    ready_checks: bool = False
    ready_handover_seconds: float = 4.5
    # An add-on cools down after this many timeouts without a delivery in between.
    cooldown_timeouts: int = 2
    # An add-on still trying when another has sent the song counts a timeout once it is
    # past its step's time and this many times its usual time to first audio (its own
    # ``Source.slow_after`` first); one with no usual time, once past its step's time.
    slow_after: float = 2.0
    # Any source cools down after this many errors in a row (an HTTP 5xx, no answer, a
    # broken answer) without a delivery in between, and again after each further one until
    # it delivers. 0: off.
    cooldown_errors: int = 3
    # A client's whole wait for the first byte (primary, fallbacks and own budgets
    # together), below typical client request timeouts.
    max_wait_seconds: float = 30.0
    availability_timeout_seconds: float = 2.0
    prepare_when_not_ready: bool = False
    warm_ahead_depth: int = 2
    warm_ahead_budget_seconds: float = 60.0
    # A recording an add-on did not have is not asked of it again for this long.
    miss_hours: float = 24.0
    # Delivered audio whose length (from its first bytes) differs from the catalog's by
    # more than the larger of these is another recording: not used, the next source is
    # tried, and that source is not asked for the recording again for a while. Both
    # 0: no check.
    length_tolerance_seconds: float = 10.0
    length_tolerance_percent: float = 5.0
    # A new routing of a song whose routing failed skips the sources that failed for it (or
    # lacked it) within this long, and goes to the others - a client's retry does not repeat
    # known failures; after it everything is tried again. 0: every routing tries all.
    retry_skip_seconds: float = 60.0
    # DASH links: of several qualities, the highest within this range (``mpd.QUALITIES``);
    # and the segments fetched at once for one join.
    dash_quality_from: str = "any"
    dash_quality_to: str = "lossless"
    # "at_once": served from the first segments on (``Dash.served``); "complete": joined
    # first (``Dash.joined``).
    dash_start: str = "at_once"
    dash_segments_at_once: int = 4


MAX_MISSES = 20000  # remembered misses (an add-on and a recording)


CUT_SECONDS = 1.0  # a source the wait cap took more than this from was cut short
# An add-on preparing the song is asked for its link again after its Retry-After, at least
# this long (seconds); one not ready within the attempt's time is "not ready in time".
MIN_PREPARING_WAIT = 0.5


# A file's first bytes that tell it from another of the same size (no strong ETag).
HEAD_BYTES = 4096


def _strong(etag: str | None) -> str | None:
    """A strong entity tag, or None."""
    return conditions.strong(etag)


def _wire(headers: dict[str, str]) -> list[tuple[bytes, bytes]]:
    """A request's headers as they are sent: each value's characters as the bytes they
    were read from (an entity tag passed on is the add-on's own, byte for byte)."""
    return [(name.encode("ascii"), value.encode("latin-1")) for name, value in headers.items()]


def known_of(pin: Pin) -> Known:
    """What a play knows of the file a link serves: by it, its later ranges are held to it."""
    return Known(
        pin.size, pin.etag, pin.source.id, pin.track_id, pin.kind, pin.kbps, pin.info.url,
        pin.content_type, pin.head, pin.final, pin.plain,
    )  # fmt: skip


def _closer(body: AsyncIterator[bytes]) -> Callable[[], Awaitable[None]]:
    async def close() -> None:
        aclose = getattr(body, "aclose", None)
        if aclose is not None:
            await aclose()

    return close


async def _link(source: Source, track_id: str, preparing: list[float]) -> StreamInfo:
    """The add-on's link for ``track_id``. While it says it is preparing the song (an HTTP
    503 with a valid ``Retry-After``), it is asked again after the time it named (half a
    second at least, each time) as often as the attempt's time allows - its budget, the
    client's wait cap; when the time named is longer than what is left, not again
    (``AddonError`` "preparing"). ``preparing``: the seconds waited, each."""
    while True:
        try:
            return await source.addon.stream(track_id)
        except AddonError as exc:
            if exc.kind != "preparing":
                raise
            wait = max(MIN_PREPARING_WAIT, exc.retry_after or 0.0)
            if wait >= anyio.current_effective_deadline() - anyio.current_time():
                raise
            _step(f"{source.name}: preparing, asked again after {wait:.1f}s")
            await anyio.sleep(wait)
            preparing.append(wait)


def _holds(pin: Pin, known: Known | None) -> bool:
    """Whether ``pin`` links the file a continuing play started with (``known``), by its
    size and strong ETag as far as both know them; a link not answered yet takes the play's
    file (its first answer checks it)."""
    if known is None:
        return True
    if known.size is None and known.etag is None:  # nothing to recognize it by: its source
        return pin.source.id == known.source_id
    if known.etag and pin.etag and pin.etag != known.etag:
        return False
    return pin.size is None or known.size is None or pin.size == known.size


def _earliest(deadline: float, cap: float | None) -> float:
    return deadline if cap is None else min(deadline, cap)


async def _either(*events: anyio.Event) -> None:
    """Wait until any of ``events`` is set."""
    async with anyio.create_task_group() as tg:

        async def wait(event: anyio.Event) -> None:
            await event.wait()
            tg.cancel_scope.cancel()

        for event in events:
            tg.start_soon(wait, event)


def _a_manifest(response: httpx.Response) -> str | None:
    """A link's answer that is a DASH manifest or an HLS playlist, not audio: "dash" or
    "hls" - by its content type, or by its first bytes (``_sniffed``)."""
    if response.extensions.get(PLAYLIST):  # (its link's first bytes: also for a 416)
        return "hls"
    if response.status_code not in (200, 206):
        return None
    kind = response.headers.get("content-type", "").split(";")[0].strip().lower()
    if kind == "application/dash+xml":
        return "dash"
    if kind in hls.CONTENT_TYPES:
        return "hls"
    return None


def _generic(response: httpx.Response) -> bool:
    """An answer whose content type does not say what it is (none, text, a generic binary
    type), in its bytes as they came, and whose file may be a playlist's size (at most 1
    MiB, or not told) - or a range past such a file's end (HTTP 416)."""
    status = response.status_code
    if status not in (200, 206, 416):
        return False
    kind = response.headers.get("content-type", "").split(";")[0].strip().lower()
    if status != 416 and not (kind in _UNTOLD or kind.startswith("text/")):
        return False
    if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
        return False
    told = response.headers.get("content-range", "")
    if told:
        total = told.rpartition("/")[2]
        return not total.isdigit() or int(total) <= hls.MAX_PLAYLIST_BYTES
    if status == 416:
        return False
    length = response.headers.get("content-length", "")
    return not length.isdigit() or int(length) <= hls.MAX_PLAYLIST_BYTES


def _undecided(response: httpx.Response) -> bool:
    """An answer that may be a playlist's while its own first bytes did not tell
    (``_sniffed``): a HEAD's one byte, a short range, a range further on, or one past the
    file's end. The link's first bytes, read by a request of their own, tell."""
    return PLAYLIST not in response.extensions and _generic(response)


async def _sniffed(response: httpx.Response) -> httpx.Response:
    """A link's answer from its file's start that may be a playlist (``_generic``): its
    first bytes read until they tell whether it is an HLS playlist (``PLAYLIST``: True or
    False; left out when the bytes there are cannot tell) - a few at most, no more once
    they rule a playlist out - and the answer as it was, those bytes first. Any other
    answer is returned as it is, nothing read: audio says it is audio, or is larger. A
    failure to read closes it."""
    if response.status_code == 416 or not _generic(response):
        return response
    told = response.headers.get("content-range", "")
    if told and not told.startswith("bytes 0-"):
        return response
    chunks = response.aiter_bytes()  # (identity: its bytes as they came)
    head = b""
    try:
        async for chunk in chunks:
            head += chunk
            if hls.verdict(head) is not None or len(head) >= SNIFFED:
                break
    except BaseException:
        with anyio.CancelScope(shield=True):
            await response.aclose()
        raise
    extensions = dict(response.extensions)
    said = hls.verdict(head)
    if said is not None:
        extensions[PLAYLIST] = said
    replayed = httpx.Response(
        response.status_code,
        headers=response.headers,
        stream=_Replayed(head, chunks, response),
        request=response.request,
        extensions=extensions,
    )
    replayed.history = response.history
    return replayed


class _Replayed(httpx.AsyncByteStream):
    """An answer's body, its first bytes read already."""

    def __init__(self, head: bytes, rest: AsyncIterator[bytes], response: httpx.Response) -> None:
        self._head, self._rest, self._response = head, rest, response

    async def __aiter__(self) -> AsyncIterator[bytes]:
        if self._head:
            head, self._head = self._head, b""
            yield head
        async for chunk in self._rest:
            yield chunk

    async def aclose(self) -> None:
        await self._response.aclose()

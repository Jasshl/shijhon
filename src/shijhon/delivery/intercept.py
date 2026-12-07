"""Interception of placeholder audio for Navidrome 0.65.0's routes.

For a placeholder song (and only then) Shijhon does work, so it checks credentials first:

- ``stream`` (GET, POST, HEAD, with or without ``.view``): streamed from add-ons; requests
  for another format or a lower bitrate that the delivered audio needs converting for are
  converted as the audio arrives where Navidrome's built-in conversion allows it
  (``delivery/converting.py``), else go download-first, then Navidrome transcodes the real
  file (one the audio already meets, or an offset alone, is a plain stream, as Navidrome
  serves such a file as it is);
- ``download``, ``getTranscodeDecision``, ``getTranscodeStream``, ``jukeboxControl``
  (``set``/``add``) and share links (``/share/s/…``, ``/share/d/…``): download-first,
  then forwarded - except a transcode decision at original quality that Navidrome answers
  with direct play, and a transcode stream with such a decision: plain streams;
- a placeholder backed by an owned recording is served as the owned song; share links
  carry a signed song ID that cannot be swapped, so there a copy of the owned file is put
  in place;
- placeholders already replaced by delivered audio are Navidrome's to serve - but a play
  that began at the add-ons keeps its file for its later ranges while the song's link
  is kept (the library's copy is another file);
- a song whose file (owned, or delivered audio) is below the listener's minimum quality
  plays from the add-ons when they have audio that meets it (``_from_addons``): a
  ``stream``, a ``download``, and a transcode stream whose decision at original quality
  was direct play (``_below_minimum``).

A catalog song that is not in the library yet is played from the add-ons without being
committed (``catalog_play``): the client's "now playing" report, or another action,
commits it. Requests for its native ID after the commit continue that play (same routing
and source). A request that needs the placeholder (another format or a lower bitrate that
its audio needs converting for) commits first.

Downloads of whole albums, artists or playlists that would include silent placeholders are
refused. Looking that up is work, so it happens only after the credential check.
"""

from __future__ import annotations

import base64
import contextlib
import itertools
import json
import logging
import math
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import urlencode

import anyio
import httpx

from shijhon.catalog.model import CatalogTrack
from shijhon.delivery import conditions, conversion_source, formed, pacing
from shijhon.delivery.ahead import AheadGate, Arrival
from shijhon.delivery.converting import (
    Conversions,
    Run,
    Wanted,
    content_length,
    converts,
    duration_of,
    plan,
)
from shijhon.delivery.converting import (
    headers as conversion_headers,
)
from shijhon.delivery.download_first import (
    DownloadFirst,
    Turn,
    Unsettled,
    catalog_track,
    track_of,
    whole,
)
from shijhon.delivery.length import PEEK_BYTES
from shijhon.delivery.limits import Limited, UserLimits
from shijhon.delivery.listening import Listener
from shijhon.delivery.playback import Deliverer
from shijhon.delivery.plays import Accept, Coming, Opened, Pin, PlayFile, Track
from shijhon.delivery.quality_gate import LibrarySong, QualityGate, refusal
from shijhon.delivery.ranges import _TYPES, ByteRange
from shijhon.delivery.signals import NoSource, PinBroken, _Changed
from shijhon.delivery.traces import Departure, Later, PlayTrace, file_plays
from shijhon.delivery.warm import WarmAhead
from shijhon.navidrome.client import NavidromeError, NavidromeService
from shijhon.placeholders.backing import OwnedRecordings
from shijhon.proxy.app import Forward, HandlerResult, Reply, RequestContext
from shijhon.proxy.auth import Caller, CheckFailed
from shijhon.proxy.forwarding import request_address
from shijhon.proxy.params import RestCall, header
from shijhon.proxy.responses import music_send, not_implemented, subsonic_error
from shijhon.proxy.upstream import (
    SENT_WHOLE,
    Receive,
    Report,
    Scope,
    Send,
    Upstream,
    relay,
    request_headers,
    response_headers,
    send_bytes,
    send_stream,
)
from shijhon.quality import ANY, Minimum
from shijhon.store import Store
from shijhon.views.answers import library_answer
from shijhon.views.ids import ABSENT

log = logging.getLogger(__name__)

# Removed from the share validation request: Navidrome must answer 200 for a valid link.
_CONDITIONAL = {
    b"range",
    b"if-range",
    b"if-match",
    b"if-none-match",
    b"if-modified-since",
    b"if-unmodified-since",
}
MAX_SHARE_TRACKS = 20
MAX_SHARE_COLLECTIONS = 20
# Listeners' latest plays of songs remembered (past it: the least recently asked for go) -
# more than the songs' links kept (``play_state.MAX_PINS``), which a play's file needs too.
MAX_PLAYS = 20000
# Plays followed past their first byte for Diagnostics' Recent starts (``_follow``): more
# than the starts it keeps (``play_state.RECENT_ROUTINGS``).
MAX_TRACES = 400
# Plays from the add-ons whose format is known for "now playing" (``now_playing``), and
# how long one is kept after its first audio.
MAX_HEARD = 2000
HEARD_SECONDS = 6 * 3600.0
# A report by another client name of the account, from the same address, this close to a
# play's start links the two (``Interceptor._link``).
LINK_SECONDS = 60.0
# Direct-play decisions of songs below their listener's minimum remembered (``_direct``).
MAX_DECISIONS = 4096
# How long a request for a new placeholder being written waits for its row.
WRITE_WAIT_SECONDS = 15.0
# How long an archive waits for Navidrome's answer to start while new placeholders wait for
# it (Navidrome lists the archive's songs before its first byte).
LISTING_ANSWER_SECONDS = 20.0
# Navidrome's HTTP error answer (Go's http.Error; getTranscodeStream also sets nosniff).
_HTTP_ERROR = [
    (b"content-type", b"text/plain; charset=utf-8"),
    (b"x-content-type-options", b"nosniff"),
]


def requested_processing(call: RestCall) -> tuple[str, int] | None:
    """The format and bitrate (kbit/s, 0: none) a stream asks for, when Navidrome may have to
    convert real audio for it; None when Navidrome 0.65.0 serves the file as it is whatever it
    is: ``format=raw`` whatever bitrate or offset it names, no format and no bitrate -
    an offset alone applies only to a conversion. Either way a plain stream, not paced
    by the downloads' limits."""
    fmt = (call.get("format") or "").lower()
    if fmt == "raw":
        return None
    try:
        bitrate = max(0, int(call.get("maxBitRate") or 0))
    except ValueError:  # Navidrome reads it as none
        bitrate = 0
    if not fmt and not bitrate:
        return None
    return fmt, bitrate


def converted(
    wanted: tuple[str, int], kind: str | None, kbps: int | None, downsampling: bool = True
) -> bool:
    """Whether Navidrome 0.65.0 would convert audio of this format (as it names a file of it)
    and bitrate for a request of ``wanted`` (format, bitrate) - as it decides for a file: the
    requested format is the file's own and its bitrate at most the requested one (or none
    requested), or no format and at most the bitrate - or any bitrate, when Navidrome has no
    downsampling format (``downsampling`` False): served as it is. What the first
    bytes did not tell counts as converted (download-first, as before)."""
    fmt, bitrate = wanted
    if fmt and fmt != kind:
        return True
    if not fmt and not downsampling:
        return False
    if not bitrate:
        return kind is None
    return kbps is None or kbps > bitrate


class _NoTurn(NoSource):
    """No routing turn among the user's lookups came in time (or the client left meanwhile)."""


class _BeingWritten(Exception):
    """A new placeholder whose write did not end in time: never forwarded to Navidrome,
    which would serve its silence as an owned song's audio."""


@dataclass
class _AsIs:
    """What a request for a format or bitrate gets: ``reply``, a plain stream (``served``:
    of audio opened) or its failure, or None: download-first (``resume``: continuing a
    routing that found no audio); ``at``: when its start was noted."""

    reply: Reply | None = None
    at: float | None = None
    resume: bool = False
    served: bool = False
    converted: bool = False  # ``reply`` is a conversion streamed as the audio arrives


@dataclass
class _Converted:
    """A catalog song's conversion streamed as its audio arrives, decided before its commit:
    the request commits first (a stream that needs converting is a use), then answers
    with it (``taken``); a request that ends otherwise closes its answer."""

    run: Run
    at: float | None
    taken: bool = False

    async def close(self) -> None:
        if not self.taken:
            await self.run.discard()


@dataclass
class _Kept:
    """What a stream's first bytes left for its download-first fetch in the same
    request: the user's turn it took, and the answer those bytes were read from - the fetch
    reads on from it, its link not asked again (also across a catalog song's commit)."""

    turn: Turn
    opened: Opened | None = None


_KEPT = "download-first:"  # a request's kept fetch of a song (by its track key)
_AS_IT_IS = object()  # a stream Navidrome serves as it is after all (``_streamed``)
_CONVERTED = "converted:"  # a request's conversion of a song decided before its commit
_ARRIVING = "ahead:arriving"  # a request's place among its client's starts not noted yet
# A listener's play of a song: (listener, the song's key, the format and bitrate asked for
# - a transcode stream's: ``_TRANSCODE``), and its start: that, and its number.
_PlayKey = tuple[Listener, str, tuple[str, int] | None]
_Start = tuple[_PlayKey, int]
# A transcode stream's play (``getTranscodeStream``): one of its own, which goes on only
# with the decision it was accepted with (``Interceptor._decided``).
_TRANSCODE = ("transcode", -1)


def named_files(call: RestCall) -> frozenset[str]:
    """The files a request names by their strong entity tags: what the app holds of the
    song (a browser's cache asks for the rest of a file so, with the tag its first answer
    gave). An add-on's file has the tag Shijhon passed on with it; Navidrome's has none of
    them. (Read as the conditions are evaluated: ``conditions.named_strong``.)"""
    return conditions.named_strong(call.headers)


_SERVE, _UNCHANGED = "serve", "unchanged"


def _held_conditions(
    headers: list[tuple[bytes, bytes]], tag: str | None, method: str = "GET"
) -> str | None:
    """How a request is answered from an earlier file Shijhon holds of a song whose audio
    is in the library (its strong entity tag ``tag``; None: it has none), by the request's
    conditions as every answer's are evaluated (``delivery/conditions.py``): ``_SERVE``
    (its bytes), ``_UNCHANGED`` (304: the app has that file), or None - not that file's to
    answer, but the library's: a condition that names another file (a failed ``If-Match``,
    an ``If-Range`` that asks for the whole file - which is the library's now), or a date
    that applies, which only Navidrome's answers carry."""
    if conditions.dated(headers):
        return None
    verdict = conditions.evaluate(headers, tag, ranged=True, method=method)
    return {conditions.PROCEED: _SERVE, conditions.NOT_MODIFIED: _UNCHANGED}.get(verdict)


async def _no_body() -> None:
    return None


def _length_of(file: PlayFile) -> int | None:
    """The size of the file a play is of, as its apps are served it."""
    if file.representation is None and file.dash is not None:
        return int(file.dash.size)
    return file.known.length


def _tag_of(file: PlayFile) -> str | None:
    """The strong entity tag of the file a play is of: the DASH file's, else what its link
    (or the file found again) told."""
    if file.representation is None and file.dash is not None:
        return str(file.dash.etag)
    return file.known.tag


def _entity_tag(headers: list[tuple[bytes, bytes]]) -> str | None:
    return header(headers, b"etag") or None


def _ago(call: RestCall) -> float:
    """How long ago the request came: its start is noted as of then (``Listening.started``),
    so that two songs a client asked for together are seen together, whatever was done
    for each first (a credential check, a catalog lookup)."""
    return max(0.0, time.monotonic() - call.arrived)


def _processing(call: RestCall) -> tuple[str, int] | None:
    """A play's processing (``_PlayKey``): the format and bitrate a stream asks for
    (``requested_processing``); a transcode stream's own (``_TRANSCODE``)."""
    if call.name == "getTranscodeStream":
        return _TRANSCODE
    return requested_processing(call)


@dataclass
class _Opening:
    """A plain stream's opening: ``open`` routes (or uses the song's link), ``starts``: at
    byte zero, ``at``: when its start was noted."""

    open: Callable[[Departure], Awaitable[Opened]]
    starts: bool
    at: float


@dataclass
class _Heard:
    """What a listener's play from the add-ons sent first (``Interceptor.now_playing``):
    the play and its number, its link (what it learns of the file later), the format and
    bitrate its first bytes told, the type it was sent as, the file's size and length as
    far as known, and when (monotonic). Also when the play began, the client's address,
    and who reported the song as playing for it: ``reported`` - its own client did;
    ``players`` - the other client names of the same account that reported it from the
    same address as the play began (an app that streams under one client name and
    reports under another: Navidrome names its "now playing" entry after the report's)."""

    play: _PlayKey
    number: int
    pin: Pin | None
    kind: str | None
    kbps: int | None
    content_type: str
    size: int | None = None
    length: float | None = None
    at: float = 0.0
    started: float = 0.0
    address: str = ""
    reported: bool = False
    players: set[str] = field(default_factory=set)


def _media(status: int, headers: list[tuple[bytes, bytes]]) -> bool:
    """Whether an answer is audio: a success, of a type that is no document (a Subsonic
    error is sent with status 200)."""
    if status not in (200, 206):
        return False
    kind = header(headers, b"content-type").split(";")[0].strip().lower()
    return not (kind.startswith("text/") or kind.endswith(("json", "xml", "javascript")))


def _total_of(headers: list[tuple[bytes, bytes]]) -> int | None:
    """The whole file's size an answer tells (its Content-Range, else its length)."""
    told = header(headers, b"content-range").rpartition("/")[2].strip()
    if not told:
        told = header(headers, b"content-length").strip()
    return int(told) if told.isascii() and told.isdigit() else None


class _Followed:
    """Notes an answer of a play for Recent starts (``Interceptor._follow``), as
    ``send_stream`` tells it: once its first bytes of audio went out - when, and where
    they came from -, and how it ended; an answer that sent none is noted when it ended.
    Made with references only; ``result`` None: Navidrome's answer. ``starts``: the
    client's request began the play (an internal open of the whole file for a later
    request is that request's)."""

    __slots__ = (
        "_by", "_call", "_headers", "_later", "_noted", "_result", "_start", "_starts",
        "_status", "_trace",
    )  # fmt: skip

    def __init__(
        self,
        by: Interceptor,
        call: RestCall,
        start: _Start,
        status: int,
        headers: list[tuple[bytes, bytes]],
        result: Opened | None,
        starts: bool = False,
    ) -> None:
        self._by, self._call, self._start, self._starts = by, call, start, starts
        self._status, self._headers, self._result = status, headers, result
        self._trace: PlayTrace | None = None
        self._later: Later | None = None
        self._noted = False

    def _renewed(self) -> bool:
        """Whether this answer came by a link renewed for its request (or for another
        request of the song it waited for): a link that came after the request did, or one
        renewed in place that its own reads used (final form)."""
        result = self._result
        pin = result.pin if result is not None else None
        if pin is None:
            return False
        if result is not None and result.relinked is not None and result.relinked[1]:
            return True
        clock = self._by.deliverer.clock
        return pin.created >= clock() - (time.monotonic() - self._call.arrived)

    def _note(self, audio: bool) -> None:
        """What the answer is, noted once (``audio``: its first bytes just went out - and
        they are audio, not a document such as a refusal)."""
        if self._noted:
            return
        self._noted = True
        audio = audio and _media(self._status, self._headers)
        by, start, result = self._by, self._start, self._result
        routing = result.routing if result is not None else None
        if routing is not None and self._starts:  # the play's first answer
            found = by._plays.get(start[0])
            if found is None or found[0] != start[1]:
                return  # (the listener began another play of the song meanwhile)
            trace = self._trace = routing.play = PlayTrace.new()
            by._traces.pop(start[0], None)
            by._traces[start[0]] = (start[1], trace)
            while len(by._traces) > MAX_TRACES:
                del by._traces[next(iter(by._traces))]
            trace.final = result is not None and result.final is not None
            if result is not None and audio:  # (bytes of it reached the client)
                by._heard_first(start, result, self._headers, self._call)
            return
        followed = self._trace = by._trace_of(start)
        if followed is None:
            return
        if result is None:
            answered = "navidrome"
        elif result.pin is not None:
            answered = "renewed" if self._renewed() else "link"
        else:
            answered = "held"  # (the copy Shijhon holds, or what it knows of that file)
        later = self._later = by._note(followed, self._call, answered, self._status, audio)
        if result is not None and result.pin is not None:
            later.source = result.source
        later.final = result is not None and result.final is not None and self._status in (200, 206)

    def first(self) -> None:
        self._note(True)

    def ended(self, sent: int, ending: str) -> None:
        self._note(False)
        trace, later, result = self._trace, self._later, self._result
        if trace is None:
            return
        broke = result.capture.broke if result is not None and result.capture else None
        if ending == SENT_WHOLE and broke is not None:
            ending = f"delivery failed ({broke})"  # (the add-on's answer read on broke off)
        if later is None:  # (the play's first answer)
            trace.sent, trace.ending = sent, ending
        else:
            later.sent, later.ending = sent, ending
            if later.answered == "link" and self._renewed():
                later.answered = "renewed"  # (final form renews a link in place, also later)
            if self._status not in (200, 206):
                return
        if sent:
            span = _span(self._status, self._headers)
            trace.next = None if span is None else span[0] + sent


class Interceptor:
    def __init__(
        self,
        store: Store,
        deliverer: Deliverer,
        download_first: DownloadFirst,
        navidrome: NavidromeService,
        upstream: Upstream,
        *,
        warm: WarmAhead | None = None,
        ahead: AheadGate | None = None,
        recordings: OwnedRecordings | None = None,
        limits: UserLimits | None = None,
        quality: QualityGate | None = None,
        conversions: Conversions | None = None,
    ) -> None:
        self.store = store
        # A stream that needs converting, converted as the add-on's answer arrives
        # (``delivery/converting.py``); None: every one goes download-first.
        self.conversions = conversions
        # Each listener's minimum quality: a file below it plays from the add-ons
        # (``delivery/quality_gate.py``).
        self.quality = quality
        # After a play of a song whose file is below the listener's minimum went to the
        # add-ons: the listener's name and the song (an upgrade of their own import).
        self.upgrade_after: Callable[[str, LibrarySong], None] | None = None
        self.limits = limits  # per user: songs looked up at the add-ons at once
        # Recordings the owner has on other albums: a catalog song plays that file.
        self.recordings = recordings
        self.deliverer = deliverer
        self.download_first = download_first
        self.engine = download_first.engine
        self.navidrome = navidrome
        self.upstream = upstream
        self.warm = warm
        self.ahead = ahead  # a client's fetches ahead of the song it plays
        # A use of an old ID found here (a conversion its audio needs): adds its
        # release back; True when it is back (``cleanup.OldIds.use``).
        self.use_old_id: Callable[[RestCall, RequestContext, str], Awaitable[bool]] | None = None
        self._share_preparing: set[str] = set()
        self._jukebox: tuple[float, bool] | None = None  # (valid until, enabled)
        # (valid until, Navidrome's DefaultDownsamplingFormat; None: not known)
        self._downsampled: tuple[float, str | None] | None = None
        # Each listener's latest play of a song (its key), as a plain stream or for a
        # format and bitrate (``requested_processing``): when it began (a number) and
        # whether at the add-ons. Once the song's audio is in the library, a play that
        # began there keeps its file for its later ranges while the song's link is kept
        # (``_on_its_file``). The newest last. Changed only through ``_set_play`` and
        # ``_drop_play``, which keep ``_at_addons``.
        self._plays: dict[_PlayKey, tuple[int, bool]] = {}
        self._play_numbers = itertools.count()
        # The songs (keys) with plays among them that began at the add-ons, and how many:
        # such a song's requests are looked at even while no one can have a minimum
        # (``_going_on``).
        self._at_addons: dict[str, int] = {}
        # Navidrome's latest direct-play decisions at original quality for songs whose
        # file is below the listener's minimum, by (listener, client, token): the formats
        # the client plays as it is (``_below_minimum``) - for new plays only. The newest
        # last.
        self._direct: dict[tuple[str, str, str], DirectPlay] = {}
        # A transcode stream's play from the add-ons (``_TRANSCODE``): its number, the
        # decisions (tokens) it goes on with and the client profile they were accepted
        # with (``_from_addons``). Kept with its play, whatever later decisions say.
        self._decided: dict[_PlayKey, tuple[int, frozenset[str], DirectPlay]] = {}
        # The file each play from the add-ons is of (its number, and that file): its later
        # ranges are held to it, whatever file another listener's play of the song is of.
        self._files: dict[_PlayKey, tuple[int, PlayFile]] = {}
        # A play from the add-ons that a new start of the song (a GET at byte zero)
        # followed: that play's number, and the start's. A start that is never answered
        # leaves the app with the audio it has, and the play goes on (``_unanswered``).
        self._earlier: dict[_PlayKey, tuple[int, int]] = {}
        # The file a play goes on with because the app named it (its number, and the
        # entity tags named): each of its answers is held to that file (``_continued``).
        self._named: dict[_PlayKey, tuple[int, frozenset[str]]] = {}
        # What happens later in each play from the add-ons whose start is in Recent starts
        # (its number, and its trace): the newest last, at most ``MAX_TRACES``.
        self._traces: dict[_PlayKey, tuple[int, PlayTrace]] = {}
        # What each listener's latest play of a song from the add-ons sent first, by their
        # account, client and the song's key: for "now playing" (``now_playing``). The
        # oldest first.
        self._heard: dict[tuple[str, str, str], _Heard] = {}
        # The latest "now playing" reports of each account's songs (``note_report``): by
        # the account and the song's key, each reporting client and address with when.
        self._reports: dict[tuple[str, str], dict[tuple[str, str], float]] = {}

    def handlers(self) -> dict[str, Any]:
        return {
            "stream": _guarded(self.stream),
            "download": _guarded(self.download),
            "getTranscodeDecision": _guarded(self.transcode),
            "getTranscodeStream": _guarded(self.transcode),
            "jukeboxControl": _guarded(self.jukebox),
        }

    async def placeholder(self, song_id: str | None, ctx: RequestContext | None = None) -> Any:
        """The placeholder's row; None for any other song. While new placeholders are being
        written, a song that is one of them - scanned before its row is recorded, or
        left half written by a stop - waits for its row, the caller's credentials checked
        first (``ctx``): forwarded, Navidrome would serve its silence as an owned song's
        audio. Raises :class:`_BeingWritten` when its write does not end in time."""
        if not song_id:
            return None
        row = await self._row(song_id)
        if row is not None or not self.engine.writing():
            return row
        if ctx is not None and await ctx.caller() is None:
            return None  # Navidrome answers with its own authentication error
        if await self.engine.written(song_id, wait=WRITE_WAIT_SECONDS) is False:
            raise _BeingWritten(song_id)
        # Read again: its write may have ended meanwhile (None: not a placeholder, or taken
        # out again - Navidrome finds no file).
        return await self._row(song_id)

    async def _row(self, song_id: str) -> Any:
        return await self.store.fetchone("SELECT * FROM placeholders WHERE song_id = ?", [song_id])

    async def silent_among(self, song_ids: list[str], *, state: str = "placeholder") -> list[str]:
        """The songs among ``song_ids`` that are still silent placeholders (or in another
        ``state``: delivered), one query per 500."""
        found: list[str] = []
        for start in range(0, len(song_ids), 500):
            chunk = song_ids[start : start + 500]
            marks = ",".join("?" * len(chunk))
            rows = await self.store.fetchall(
                f"SELECT song_id FROM placeholders WHERE state = ?"  # noqa: S608
                f" AND song_id IN ({marks})",
                [state, *chunk],
            )
            found += [row["song_id"] for row in rows]
        return found

    @staticmethod
    def _swap(call: RestCall, key: str, mapping: dict[str, str]) -> Forward:
        return Forward(call.rewritten(lambda k, v: mapping.get(v) if k == key else None))

    # --- stream ----------------------------------------------------------------------

    async def stream(self, call: RestCall, ctx: RequestContext) -> HandlerResult:
        self.arriving(call, ctx)  # (before anything that can take a while)
        ident = call.get("id") or ""
        engine = self.engine
        # An old ID of a release taken out first: its record plays it, also while an
        # add-back of it is under way or was left half done - never waited for here.
        row = await self._row(ident) if ident else None
        if row is None and not engine.removed_song(ident):
            row = await self.placeholder(ident, ctx)
        if row is None and (ref := engine.removed_song(ident)):
            caller = await ctx.caller()  # before any work for it
            if caller is None:
                return None  # Navidrome answers with its own credential error
            # (an ID the owner's own song has now drops the record: Navidrome's song)
            record = await engine.removed_row(ident) if await engine.still_removed(ident) else None
            if record is not None:
                return await self._removed(call, ctx, caller, record)
            # Added back, or its release made anew, meanwhile: once that is done (the
            # release's lock), a placeholder again - never Navidrome's silent file before
            # (within the client's wait cap).
            with anyio.move_on_after(self.deliverer.settings.max_wait_seconds) as waited:
                async with engine.lock_for(ref):
                    row = await self.placeholder(ident)
            if waited.cancelled_caught:
                return subsonic_error(call, 0, "audio unavailable: its album is being added")
        # Its start noted at once, before any slower work: how it compares with the client's
        # other starts is told by when each came (``AheadGate.note``).
        await self.begin(call, ctx, track_of(row).key if row is not None else ident, row is None)
        if row is None:
            if (going := await self._going_on(call, ctx, ident)) is not None:
                return going  # a play from the add-ons: its later ranges stay on their file
            low = await self._below(ctx, ident)
            if low is not None:  # its file is below the listener's minimum: the add-ons
                caller, song, minimum = low
                return await self._from_addons(
                    call, ctx, caller, song.track(), minimum, upgrade=song
                )
            # An owned song: its start still tells fetches ahead apart.
            await self._note_start(call, ctx, call.get("id"))
            # (New placeholders written while that was noted - a credential check can take
            # a moment: looked at again, so that the last look comes just before Navidrome
            # gets the request.)
            if ident and engine.writing() and not engine.removed_song(ident):
                row = await self.placeholder(ident, ctx)
            if row is None:
                return None
        caller = await ctx.caller()  # before any work for the placeholder
        if caller is None:
            return None  # Navidrome answers with its own authentication error
        return await self._placeholder_stream(call, ctx, caller, row)

    async def _placeholder_stream(
        self, call: RestCall, ctx: RequestContext, caller: Caller, row: Any,
        as_is: _AsIs | None = None,
    ) -> HandlerResult:  # fmt: skip
        """A placeholder's stream (credentials checked). ``as_is``: what its request for a
        format or bitrate was found to need already (an old ID's, just added back)."""
        row = await self._settled(row)
        if row is None:
            return None
        who, track = (caller.username, call.client), track_of(row)
        start = self._starting(call, ctx, who, track.key)
        delivered = row["state"] == "delivered"
        if not delivered:
            self.deliverer.revived(track)  # (a placeholder: no file of it is the library's)
        elif reply := self._earlier_file(
            call, ctx, who, track, start, await self._representation(call)
        ):
            return reply
        backing = None if delivered else await self._backing(row)
        if self.quality is not None and (delivered or backing):
            minimum = await self.quality.minimum(caller.username)
            heard = str(row["song_id"]) if delivered else str(backing)
            if minimum != ANY and await self.quality.below(caller.username, heard) is not None:
                # Its file (delivered audio, or the owned recording it plays) is below the
                # listener's minimum: the add-ons, the file only when they have nothing.
                if delivered or requested_processing(call) is None:
                    fallback = (
                        None if delivered else self._swap(call, "id", {row["song_id"]: heard})
                    )
                    return await self._from_addons(call, ctx, caller, track, minimum, fallback)
                backing = None  # converted: download-first takes the add-ons' audio
        if delivered or backing:
            # Played from a file: its start still tells fetches ahead apart.
            await self._note_start(call, ctx, track.key)
            if delivered:
                if start is not None:
                    self._resolved(start)  # (a new play, the library's)
                    self._handed(call, ctx, start)
                return None
            assert backing is not None
            return self._swap(call, "id", {row["song_id"]: backing})
        wanted = requested_processing(call)
        if wanted is not None:
            if as_is is None:
                as_is = await self._as_is(call, ctx, track, who, wanted, start, convert=True)
            if as_is.reply is not None:
                return as_is.reply  # the delivered audio meets it, or it is streamed converted
            kept: _Kept | None = ctx.kept.pop(_KEPT + track.key, None)
            failure = await self.download_first.ensure(
                row["song_id"], caller.username,
                playing=self._playing(call, who, track, as_is.at), resume=as_is.resume,
                turn=kept.turn if kept else None, handed=kept.opened if kept else None,
            )  # fmt: skip
            if failure is None:
                return None
            if as_is.resume:  # it continued a routing that found no audio: no third one
                return subsonic_error(call, 0, f"audio unavailable: {failure}")
            log.info("download-first failed (%s); streaming the source format", failure)
            # Its routing continues: the source it cut short first, never the ones it is
            # done with.
            return self._serve(call, track, ctx.head, who, resume=True, start=start)
        return self._serve(call, track, ctx.head, who, start=start)

    async def _removed(
        self, call: RestCall, ctx: RequestContext, caller: Caller, row: Any
    ) -> HandlerResult:
        """An old song ID of a release the cleanup took out, streamed: played from the
        add-ons as its record has the song, adding nothing back - as a catalog song not in
        the library plays: also another format or bitrate its audio already
        meets. One its audio needs converting for is a use: the release is added back first
        (``use_old_id``), then it goes the placeholder's way (download-first); one that could
        not be added back plays here all the same, in the source format. A backing owned
        recording plays that file."""
        who = (caller.username, call.client)
        start = self._starting(call, ctx, who, track_of(row).key)
        backing = await self._backing(row)
        if backing and not await self._stands_in(caller, backing):
            if requested_processing(call) is None:
                minimum = await self._minimum(caller)
                fallback = self._swap(call, "id", {str(row["song_id"]): backing})
                return await self._from_addons(call, ctx, caller, track_of(row), minimum, fallback)
            backing = None  # a conversion goes the placeholder's way (download-first)
        if backing:
            await self._note_start(call, ctx, track_of(row).key)
            return self._swap(call, "id", {str(row["song_id"]): backing})
        wanted = requested_processing(call)
        if wanted is not None:
            as_is = await self._as_is(call, ctx, track_of(row), who, wanted, start)
            if as_is.reply is not None:
                return as_is.reply  # no converting: a plain stream, nothing added back
            use = self.use_old_id
            song = str(row["song_id"])
            if not (as_is.resume or ctx.head or use is None) and await use(call, ctx, song):
                back = await self.placeholder(song)  # a placeholder again
                if back is None:
                    return None  # (added back under another ID: Navidrome's answer for this)
                return await self._placeholder_stream(call, ctx, caller, back, as_is)
            return self._serve(call, track_of(row), ctx.head, who, resume=as_is.resume, start=start)
        return self._serve(call, track_of(row), ctx.head, who, start=start)

    async def catalog_play(
        self,
        call: RestCall,
        ctx: RequestContext,
        track: CatalogTrack,
        *,
        tags: Callable[[], Awaitable[str | None]] | None = None,
    ) -> HandlerResult:
        """A catalog song that is not in the library, played (credentials checked): served
        from the add-ons, committing nothing - or, when the owner has its recording
        on another album, that file through Navidrome. None when the request needs the
        placeholder - another format or a lower bitrate its audio needs converting
        for: the caller commits first. ``tags``: how the tags its placeholder will have
        are computed - begun now, beside its routing: its audio is served in the form its
        library file will have from the start (``Coming``)."""
        caller = await ctx.caller()
        if caller is None:
            return None
        who = (caller.username, call.client)
        start = self._starting(call, ctx, who, catalog_track(track).key)
        if self.recordings is not None and (ident := call.get("id")):
            try:
                owned = await self.recordings.find(track)
            except Exception as exc:  # the add-ons, then
                log.info("owned recording lookup failed: %s", type(exc).__name__)
                owned = None
            if owned is not None and not await self._stands_in(caller, owned):
                if requested_processing(call) is None:
                    minimum = await self._minimum(caller)
                    fallback = self._swap(call, "id", {ident: owned})
                    played = catalog_track(track)
                    return await self._from_addons(call, ctx, caller, played, minimum, fallback)
                owned = None  # converted: committed first (its placeholder is gated alike)
            if owned is not None:
                played = catalog_track(track)
                await self._note_start(call, ctx, played.key, played)
                return self._swap(call, "id", {ident: owned})
        wanted = requested_processing(call)
        if wanted is not None:  # needs converting: None (committed first, download-first)
            # (Streamed converted: from its audio in final form, as a plain play's - its
            # tags looked up only for a request that could be.)
            convert = False
            if self.conversions is not None:
                downsampling = await self._downsampling_format() if not wanted[0] else None
                convert = self.conversions.could(call, wanted, downsampling) is None
            heard = catalog_track(track)
            if convert and tags is not None:
                coming = Coming(tags)
                coming.start(self.deliverer.background)
                heard = replace(heard, coming=coming)
            as_is = await self._as_is(call, ctx, heard, who, wanted, start, convert=convert)
            if as_is.converted and isinstance(as_is.reply, Run):
                # A use all the same: committed first, then streamed converted from the
                # answer opened (its file in the form the library's will have).
                kept = _Converted(as_is.reply, as_is.at)
                ctx.kept[_CONVERTED + heard.key] = kept
                ctx.closing.push_async_callback(kept.close)
                return None
            if as_is.reply is None and as_is.resume:
                # No audio to tell by: the source-format stream continues that
                # routing, committing nothing.
                played = catalog_track(track)
                return self._serve(call, played, ctx.head, who, resume=True, start=start)
            return as_is.reply
        played = catalog_track(track)
        if tags is not None:
            coming = Coming(tags)
            coming.start(self.deliverer.background)
            played = replace(played, coming=coming)
        return self._serve(call, played, ctx.head, who, start=start)

    # --- each listener's minimum quality (delivery/quality_gate.py) -------------------

    async def _minimum(self, caller: Caller) -> Minimum:
        return ANY if self.quality is None else await self.quality.minimum(caller.username)

    async def _stands_in(self, caller: Caller, song_id: str) -> bool:
        """Whether the file of ``song_id`` may play for a catalog song (or a placeholder)
        this listener plays: not below their minimum."""
        return self.quality is None or await self.quality.stands_in(caller.username, song_id)

    async def _below(
        self, ctx: RequestContext, ident: str
    ) -> tuple[Caller, LibrarySong, Minimum] | None:
        """For a song with its own file (no placeholder): the caller, the song and their
        minimum when its file is below that minimum; None otherwise - Navidrome's file, with
        nothing more asked (no catalog or add-on work); also, when no one can have a
        minimum, no credential check or look-up of the listener."""
        if self.quality is None or not ident or not await self.quality.anyone():
            return None
        try:
            caller = await ctx.caller()
        except CheckFailed:
            return None  # Navidrome answers for its own file
        if caller is None:
            return None
        minimum = await self.quality.minimum(caller.username)
        if minimum == ANY:
            return None
        song = await self.quality.below(caller.username, ident)
        return None if song is None else (caller, song, minimum)

    async def _going_on(
        self, call: RestCall, ctx: RequestContext, ident: str, track: Track | None = None
    ) -> Reply | None:
        """A later range of the listener's play of a song with its own file that began at
        the add-ons - its file was below their minimum then (``_from_addons``): it stays on
        the add-ons' file whatever the file's quality is now (an upgrade, another file,
        another minimum, also no one's minimum at all) - never the same offsets of another
        file. An owned song's play goes on there (its link renewed when it expired); a
        catalog song's delivered audio (``track``) while the song's link is kept
        (``_on_its_file``, as its ``stream``). A transcode stream's later range goes on
        with a decision its play went on with (``_decided``), whatever decisions came
        after; another token is Navidrome's to accept first (``_below_minimum``), and one
        it refuses gets its answer. None otherwise: the request is looked at as a new one
        - a GET at byte zero begins the listener's next play of the song, wherever it is
        served from (``_starting``): the earlier play's file no longer counts. A transcode
        decision is no play. While no one can have a minimum, an owned song with no play
        at the add-ons under way (``_at_addons``, in memory) is Navidrome's at once, its
        credentials not checked."""
        if self.quality is None or not ident or ctx.head or not self._plays:
            return None
        if call.name == "getTranscodeDecision":
            return None
        if track is None and not self._at_addons.get(ident) and not await self.quality.anyone():
            return None  # (no one has a minimum: an owned song's credentials not checked)
        try:
            caller = await ctx.caller()
        except CheckFailed:
            return None  # Navidrome answers for its own file
        if caller is None:
            return None
        who = (caller.username, call.client)
        play = (who, track.key if track else ident, _processing(call))
        if self._starts(call, ctx.head):
            if play in self._plays:
                self._starting(call, ctx, who, play[1])
            return None
        found = self._plays.get(play)
        if found is None or not found[1]:
            return None
        if play[2] == _TRANSCODE and not self._goes_on(play, found[0], call):
            return None
        if track is None:
            song = await self.quality.song(ident)
            track = song.track() if song is not None else Track(ident, None, "", "", 0)
        elif not self._on_its_file(call, ctx, who, track):
            return None
        start = self._starting(call, ctx, who, track.key)
        http_errors = call.name == "getTranscodeStream"
        return self._serve(call, track, ctx.head, who, http_errors=http_errors, start=start)

    async def _from_addons(
        self,
        call: RestCall,
        ctx: RequestContext,
        caller: Caller,
        track: Track,
        minimum: Minimum,
        fallback: HandlerResult = None,
        *,
        plays: Callable[[str | None], bool] | None = None,
        upgrade: LibrarySong | None = None,
        decision: tuple[str, DirectPlay] | None = None,
    ) -> HandlerResult:
        """A song whose file is below the listener's minimum, played from the add-ons under
        the song's own ID - or ``fallback`` (None: Navidrome's file) when they have
        nothing, or only audio that told a quality below the minimum too: audio below it is
        passed over for the next add-on, in the routing's order and budget. Nothing is
        written: a plain stream, or a format and bitrate their audio meets as it is (one it
        needs converting for plays the file, converted by Navidrome). ``plays``: whether
        the app plays audio of a format as it is (a transcode stream's direct play: what it
        does not play is passed over too). A later range stays where its play began: the
        add-ons' audio is another file than the library's. ``upgrade``: a song with its own
        file, whose play from the start, served from the add-ons, may upgrade a person's
        own imported song with their audio afterwards (``music_imports/upgrade.py``).
        ``decision``: a transcode stream's - its token and client profile, accepted by
        Navidrome: its play goes on with it, and with another one of the same profile."""
        who = (caller.username, call.client)
        http_errors = call.name == "getTranscodeStream"  # as Navidrome answers it
        parsed = ByteRange.parse(header(call.headers, b"range") or None)
        if not (parsed is None or parsed.at_zero):
            play = (who, track.key, _processing(call))
            found = self._plays.get(play)
            if found is None or not found[1]:
                return fallback  # a play that began on the file goes on there
            if decision is not None and not self._accept_decision(play, found[0], decision):
                return fallback  # another client profile than its play's: the file's
            start = self._starting(call, ctx, who, track.key)
            return self._serve(call, track, ctx.head, who, http_errors=http_errors, start=start)
        start = self._starting(call, ctx, who, track.key)
        if decision is not None and start is not None:
            self._decided[start[0]] = (start[1], frozenset({decision[0]}), decision[1])

        def accept(kind: str | None, kbps: int | None) -> str | None:
            why = refusal(minimum, kind, kbps)
            if why is None and plays is not None and not plays(kind):
                why = f"the app does not play {kind or 'audio of an unknown format'} as it is"
            return why

        def played() -> None:
            # The add-ons had it well enough: a person's own imported song may be upgraded
            # with their audio after a play from the start.
            later = self.upgrade_after
            if upgrade is not None and later is not None and self._starts(call, ctx.head):
                later(caller.username, upgrade)

        wanted = requested_processing(call)
        if wanted is not None:
            with file_plays():  # (none: the file plays, converted by Navidrome)
                as_is = await self._as_is(call, ctx, track, who, wanted, start, accept=accept)
            if as_is.served:
                played()
            return as_is.reply if as_is.reply is not None else fallback
        opening = self._opening(
            call, track, ctx.head, who, accept=accept, play=self._file_of(start)
        )
        try:
            with file_plays():  # (Diagnostics: no audio there is a play of its file)
                opened = await opening.open(Departure())
        except (NoSource, PinBroken) as exc:
            log.info("%r: no audio at the add-ons that does (%s); its file plays", track.title, exc)
            return fallback
        except Exception as exc:  # the file, never a 500
            log.warning("add-on audio failed: %s; the file plays", type(exc).__name__)
            return fallback
        played()
        return self._serve(
            call, track, ctx.head, who, http_errors=http_errors, opening=opening, opened=opened,
            start=start,
        )  # fmt: skip

    async def _note_start(
        self, call: RestCall, ctx: RequestContext, key: str | None, track: Track | None = None
    ) -> None:
        """A play of a file (owned, backed or delivered) started at byte zero: noted for the
        classification of fetches ahead, for a verified caller (cached check); a catalog
        song's (``track``) gets warm-ahead of the next ones, as a play from the add-ons."""
        if not key or self.warm is None:
            return
        parsed = ByteRange.parse(header(call.headers, b"range") or None)
        if call.http_method == "HEAD" or not (parsed is None or parsed.at_zero):
            return
        noting = self.ahead is not None and self.ahead.window > 0
        if not noting and track is None:
            return
        try:
            caller = await ctx.caller()
        except CheckFailed:
            return  # nothing noted: Navidrome answers for its own file
        if caller is None:
            return
        who = (caller.username, call.client)
        at = self._noted(call, who, key)
        if track is not None:
            self.warm.started(who, track, at)

    async def begin(
        self, call: RestCall, ctx: RequestContext, key: str, owned: bool = False
    ) -> None:
        """A stream's start at byte zero, noted for a verified caller (cached check) as soon
        as its song's key is known - before catalog lookups, quality checks and routing -,
        so that its class as a play or a fetch ahead does not depend on which of the
        client's requests got through that work first. An owned song's only while fetches
        ahead are told apart."""
        if self.warm is None or not key or call.noted is not None:
            return
        if not self._starts(call, ctx.head):
            return
        if owned and (self.ahead is None or self.ahead.window <= 0):
            return
        self.arriving(call, ctx)
        try:
            caller = await ctx.caller()
        except CheckFailed:
            return
        if caller is None:
            return
        found: tuple[Listener, Arrival] | None = ctx.kept.get(_ARRIVING)
        if self.ahead is not None and found is not None:
            # Its client's requests that came before it are noted first.
            claimed, entry = found
            await self.ahead.settle(claimed, entry.at, entry)
        self._noted(call, (caller.username, call.client), key)
        if self.ahead is not None and found is not None:
            self.ahead.arrived(*found)

    def arriving(self, call: RestCall, ctx: RequestContext) -> None:
        """A request that may start a song (a GET at byte zero) came: the client's later
        starts wait for it to be noted (``AheadGate.settle``) - or, if it is none, for the
        request's end. By the user it names, not verified yet."""
        if self.ahead is None or self.warm is None or self.ahead.window <= 0:
            return
        if _ARRIVING in ctx.kept or call.noted is not None or not self._starts(call, ctx.head):
            return
        claimed = ((call.get("u") or "").lower(), call.client)
        at = self.warm.listening.clock() - _ago(call)
        entry = self.ahead.arriving(claimed, at)
        if entry is None:
            return
        ctx.kept[_ARRIVING] = (claimed, entry)
        gate = self.ahead

        async def gone() -> None:
            gate.arrived(claimed, entry)

        ctx.closing.push_async_callback(gone)

    def _noted(self, call: RestCall, who: Listener, key: str) -> float:
        """When the request's start was noted - now, as of when the request came, the first
        time (for warm-ahead and the fetch-ahead classification)."""
        assert self.warm is not None
        if call.noted is None:
            call.noted = self.warm.listening.started(who, key, _ago(call))
            if self.ahead is not None:
                self.ahead.note(who, key, call.noted)
        return call.noted

    @staticmethod
    def _starts(call: RestCall, head: bool) -> bool:
        """Whether the request begins a play: a GET (not a HEAD) at byte zero."""
        parsed = ByteRange.parse(header(call.headers, b"range") or None)
        return not head and (parsed is None or parsed.at_zero)

    def _starting(
        self, call: RestCall, ctx: RequestContext, who: Listener, key: str
    ) -> _Start | None:
        """The listener's play of the song (as a plain stream, or for its format and
        bitrate) that a GET belongs to, for ``_began`` (None: a HEAD). A GET at byte zero
        begins the next one, wherever it is served from: the earlier play's file no longer
        counts - unless that start goes on with it (``_unanswered``, ``_again``). A start
        that comes while the one before it is still undecided (``_earlier``: two requests
        of the app at once) follows the same play from the add-ons. A later range belongs to
        the play under way (one that began elsewhere, or before a restart, is new)."""
        if ctx.head:
            return None
        play = (who, key, _processing(call))
        found = self._plays.get(play)
        if found is None or self._starts(call, ctx.head):
            number = next(self._play_numbers)
            before = self._earlier.pop(play, None)
            if found is not None and found[1]:
                self._earlier[play] = (found[0], number)  # (until this start is answered)
            elif found is not None and before is not None and before[1] == found[0]:
                self._earlier[play] = (before[0], number)  # (the start before is undecided)
            found = (number, False)
            if self._heard:  # (another play of the song began, in any form: not shown)
                self._heard.pop((who[0], who[1], key), None)
        self._set_play(play, found)
        while len(self._plays) > MAX_PLAYS:
            self._drop_play(next(iter(self._plays)))
        return play, found[0]

    def _set_play(self, play: _PlayKey, found: tuple[int, bool]) -> None:
        """The listener's play of the song is ``found`` (its number, whether it began at
        the add-ons), the newest (the oldest go first)."""
        self._drop_play(play, decided=False)
        self._plays[play] = found
        if found[1]:
            self._at_addons[play[1]] = self._at_addons.get(play[1], 0) + 1

    def _drop_play(self, play: _PlayKey, *, decided: bool = True) -> None:
        """The listener's play of the song is no longer remembered (``decided``: nor the
        decisions it went on with)."""
        found = self._plays.pop(play, None)
        if decided:  # (a play set again keeps its decisions and its file)
            self._decided.pop(play, None)
            self._files.pop(play, None)
            self._earlier.pop(play, None)
            self._named.pop(play, None)
            self._traces.pop(play, None)
            self._not_heard(play)
        if found is not None and found[1]:
            left = self._at_addons.get(play[1], 0) - 1
            if left > 0:
                self._at_addons[play[1]] = left
            else:
                self._at_addons.pop(play[1], None)

    def _goes_on(self, play: _PlayKey, number: int, call: RestCall) -> bool:
        """Whether a transcode stream's later range goes on with the play under way: its
        token one the play went on with - accepted by Navidrome for it, with its profile.
        Kept with the play, whatever decisions came after (the same token with another
        profile in the same second, a bitrate limit, older decisions forgotten): those
        decide the client's next plays (``_direct``)."""
        bound = self._decided.get(play)
        token = call.get("transcodeParams") or ""
        return bound is not None and bound[0] == number and token in bound[1]

    def _accept_decision(
        self, play: _PlayKey, number: int, decision: tuple[str, DirectPlay]
    ) -> bool:
        """Another decision Navidrome accepted for a transcode stream's play under way: the
        play goes on with it too when it has the play's profile."""
        bound = self._decided.get(play)
        token, profile = decision
        if bound is None or bound[0] != number or bound[2] != profile:
            return False
        self._decided[play] = (number, bound[1] | {token}, profile)
        return True

    def _began(self, start: _Start) -> None:
        """The play ``start`` was served from the add-ons (its first bytes are sent) -
        unless the listener began another play of the song meanwhile."""
        play, number = start
        found = self._plays.get(play)
        if found is not None and found[0] == number and not found[1]:
            self._plays[play] = (number, True)  # (in its place)
            self._at_addons[play[1]] = self._at_addons.get(play[1], 0) + 1
            self._earlier.pop(play, None)  # (the app has this play's audio now)

    def _unanswered(self, start: _Start) -> None:
        """The start ``start`` got no audio from the add-ons (the app left before its
        first byte, or none came): the play from the add-ons it followed goes on - the app
        has that play's audio and nothing else, and its later ranges stay on that file.
        Unless the listener began the song once more meanwhile."""
        play, number = start
        earlier = self._earlier.get(play)
        if earlier is None or earlier[1] != number:
            return
        del self._earlier[play]
        if self._plays.get(play) == (number, False):
            self._set_play(play, (earlier[0], True))

    def _resolved(self, start: _Start) -> None:
        """The start ``start`` is decided as a new play elsewhere (the library's file): the
        play from the add-ons before it no longer goes on."""
        play, number = start
        earlier = self._earlier.get(play)
        if earlier is not None and earlier[1] == number:
            del self._earlier[play]

    def _again(self, call: RestCall, track: Track, who: Listener, start: _Start) -> Reply | None:
        """A range from byte zero of a song whose audio is in the library, after the
        listener's play of it from the add-ons with the same app, format and bitrate (a
        plain stream: none), while Shijhon holds that play's file over the range (what an
        answer filled, or the DASH file it was read from): that play goes on, from that
        file (None: a new play, as before).

        A byte-zero request is no sign that the app holds nothing of the song: a web
        player's media cache asks for a song's start again - after it loaded the song ahead
        and set it aside, say - and joins the answer to the rest of the file it kept, asking
        with no condition that names the file. Navidrome's copy is another file (tagged,
        other offsets): its start before the add-ons' bytes is a decode error, and the song
        sticks. Not this rule's: a request with no range (a whole file afresh: a new play),
        several ranges, and conditions that name another file or a date
        (``_held_conditions``) - Navidrome answers those as before.

        The file is leased when the answer begins, and the play goes on only then: a file
        let go of in the moment since leaves the request a new play, the library's."""
        asked = header(call.headers, b"range")
        if not asked or "," in asked or not self._starts(call, False):
            return None
        play, number = start
        earlier = self._earlier.get(play)
        if earlier is None or earlier[1] != number:
            return None
        found = self._files.get(play)
        if found is None or found[0] != earlier[0]:
            return None
        file = found[1]
        named = named_files(call)
        if named and _tag_of(file) not in named:
            return None  # (it names another file: ``_named_start`` looks for that one)

        def goes_on() -> _Start | None:
            if self._earlier.get(play) != earlier or self._plays.get(play) != (number, False):
                return None  # (the listener began the song once more meanwhile)
            del self._earlier[play]
            self._set_play(play, (earlier[0], True))
            log.info(
                "%r: the app asks for its start again after a play from the add-ons: that"
                " play's file, which Shijhon holds",
                track.title,
            )
            return play, earlier[0]

        return self._held_start(call, track, who, start, file, _tag_of(file), goes_on)

    def _earlier_file(
        self,
        call: RestCall,
        ctx: RequestContext,
        who: Listener,
        track: Track,
        start: _Start | None,
        representation: tuple[tuple[str, int] | None, bool] = (None, True),
    ) -> Reply | None:
        """A request for a song whose audio is in the library, answered from an earlier
        file of it - one the add-ons served, which is another file than the library's -
        or None: the library's. The file is chosen for this request first, and nothing is
        waited for between choosing it and answering by it:

        1. a file the request names that Shijhon holds, whoever plays what - chosen by
           its name alone, for a GET and for a HEAD (``start`` None: it is no play, and
           begins or moves none), whatever range is asked for: its conditions are
           evaluated against that file, and then its range against that file's size;
        2. else the file the listener's play is of: for a later range of a play that began
           at the add-ons, and for its start asked again.

        A file that went into the library exactly as it was served is no earlier file: it
        is the library's for good (``Deliverer.retired``), and Navidrome answers - also for
        a request that names the tag Shijhon gave it. Never an earlier file for a request
        without a range (the whole file asked for afresh), nor for a tag of Shijhon's own
        that names no file it holds: no add-on is asked for that and nothing is made
        again.

        ``representation``: the format and bitrate the request asks for
        (``requested_processing``) and whether Navidrome has a downsampling format. An
        earlier file answers it only when that file meets it as it is: another
        representation (a conversion) is never chosen by a condition that names the
        original, nor served its bytes - Navidrome converts the library's file then, as a
        fresh conversion, its conditions its own."""
        deliverer = self.deliverer
        wanted, downsampling = representation

        def as_it_is(file: PlayFile | None) -> bool:
            if wanted is None:
                return True
            kind = file.known.kind if file is not None else None
            if kind is None or file is None:
                return False
            kbps = file.known.kbps
            if wanted[1]:  # a limit: against the held file's bitrate as Navidrome reads it
                kbps = self._held_bitrate(track, file) or kbps
            return not converted(wanted, kind, kbps, downsampling)

        tags = named_files(call)
        starts = self._starts(call, False)  # (where its range begins, a HEAD's too)
        play = (who, track.key, _processing(call))
        found = self._files.get(play)
        mine = found[1] if found is not None else None

        def librarys() -> None:
            # (The play's own file is the library's now: its play is the library's.)
            if mine is None or not deliverer.retired(track, mine):
                return
            current = self._plays.get(play)
            if current is not None and current[1]:
                self._set_play(play, (current[0], False))
            self._earlier.pop(play, None)
            self._named.pop(play, None)

        named = deliverer.held_named(track, tags) if tags else None
        if named is not None and not as_it_is(named):
            named = None  # (a file of another representation than the one asked for)
        if named is not None:
            if deliverer.retired(track, named):
                librarys()
                return None
            reply = self._named_start(call, track, who, start, later=not starts, file=named)
            if reply is not None:
                return reply  # (a file Shijhon holds, named by the app: by that file)
        if start is None:
            return None  # (a HEAD: of no play)
        if wanted is not None and not as_it_is(mine):
            return None  # (a conversion of the library's file: Navidrome's)
        if mine is not None and deliverer.retired(track, mine):
            librarys()
            return None
        if self._on_its_file(call, ctx, who, track):
            # A play that began at the add-ons, its audio put in the library meanwhile: its
            # later ranges stay on the file it plays, never at the same offsets of
            # Navidrome's copy (another file).
            return self._serve(call, track, ctx.head, who, start=start, fallback=True)
        if again := self._again(call, track, who, start):
            # The same app asks for the song's start again after such a play, while
            # Shijhon holds that play's file: that file - a web player joins that start
            # to what it kept of the file.
            return again
        mentioned = conditions.mentioned(call.headers)
        if (
            tags
            and wanted is None
            and not starts
            and not any(tag.startswith(conditions.OWN) for tag in mentioned)
        ):
            # A later range of a play Shijhon does not know as one from the add-ons (a
            # restart since, or the app began the song anew meanwhile and still holds the
            # earlier audio), from an app that names the file it holds - one an add-on has
            # as it is, under the add-on's own tag: that file's bytes, never Navidrome's
            # copy at its offsets while it is to be had. (Not when a tag of Shijhon's own
            # is among those its conditions list, a weak one too: such a file is one
            # Shijhon made, and holds or does not - the request is Navidrome's then, with
            # all its conditions, and no add-on is asked for it.)
            return self._named_file(call, track, who, start, tags)
        return None

    def _named_start(
        self,
        call: RestCall,
        track: Track,
        who: Listener,
        start: _Start | None,
        *,
        later: bool = False,
        file: PlayFile | None = None,
    ) -> Reply | None:
        """A range from byte zero of a song whose audio is in the library, naming a file
        Shijhon holds of the song (by its strong entity tag: what an answer filled, or a
        DASH file it keeps) when it knows no play of the app's from it - after a restart of
        the play's record, a request for the whole file in between, or another device under
        the same name: that file, and the play goes on with it (None: as before).

        A browser's cache that kept part of the file asks for its start again so
        (``If-None-Match``, then the rest with ``If-Range``): answered from the file it
        names - unchanged (304) when it has it - its later ranges stay there. ``later``: a
        later range that names such a file, the same way. Never a request without a range:
        the whole file asked for afresh is the library's. ``start`` None: a HEAD, answered
        by the same file as a GET would be, of no play."""
        asked = header(call.headers, b"range")
        if not asked or "," in asked or self._starts(call, False) == later:
            return None
        if file is None:
            named = named_files(call)
            file = self.deliverer.held_named(track, named) if named else None
        if file is None:
            return None
        if start is None:
            return self._held_start(
                call, track, who, None, file, _tag_of(file), lambda: None, named=True
            )
        play, number = start

        def goes_on() -> _Start | None:
            if later and self._plays.get(play) == (number, True):
                self._files[play] = (number, file)  # (a play at the add-ons: by this file)
                return start
            if self._plays.get(play) != (number, False):
                return None  # (the listener began the song once more meanwhile)
            self._set_play(play, (number, True))
            self._files[play] = (number, file)
            self._resolved(start)
            log.info(
                "%r: a start names a file Shijhon holds of the song: its play goes on with it",
                track.title,
            )
            return start

        return self._held_start(call, track, who, start, file, _tag_of(file), goes_on, named=True)

    def _held_start(
        self,
        call: RestCall,
        track: Track,
        who: Listener,
        start: _Start | None,
        file: PlayFile,
        tag: str | None,
        goes_on: Callable[[], _Start | None],
        *,
        named: bool = False,
    ) -> Reply | None:
        """A range served from a file Shijhon holds of the song (``_again``,
        ``_named_start``), as the request's conditions have it (``_held_conditions``; None:
        not that file's to answer). The file is leased when the answer begins, and only then
        does the play go on with it (``goes_on``: the play the answer belongs to, or None);
        a file let go of in the moment since leaves the request a new play, the library's.

        ``named``: the request names the file, which is held whole - it is that file's
        to answer whatever range is asked for. Its conditions come first ("not modified"
        needs none of its bytes); then the range, against that file's size: one past its
        end is refused as that file's (416, with its size and tag), never read off the
        library's copy. ``start`` None: a HEAD - the same answer's headers, of no play."""
        asked = header(call.headers, b"range")
        verdict = _held_conditions(call.headers, tag, call.http_method)
        if verdict is None:
            return None
        head = start is None
        length = _length_of(file) if named else None
        wanted = ByteRange.parse(asked or None) if named else None
        past = wanted is not None and bool(length) and wanted.resolve(length or 0) is None
        told = named and (past or verdict == _UNCHANGED)  # (answered by what it is alone)
        if not self.deliverer.holds_file(track, file, "bytes=0-0" if told else asked):
            return None
        own = [(b"etag", conditions.wire(tag))] if tag else []

        async def reply(receive: Receive, send: Send) -> None:
            if told and past and verdict != _UNCHANGED:
                if start is not None:
                    self._resolved(start)
                beyond = [(b"content-range", f"bytes */{length}".encode()), *own]
                opened: Opened | None = Opened(
                    416, [*beyond, (b"content-length", b"0")], None, _no_body
                )
                going = None
            elif told:
                opened, going = Opened(304, own, None, _no_body), goes_on()
            else:
                opened = await self.deliverer.held_answer(track, asked, file)
                if opened is None:
                    if start is not None:
                        self._resolved(start)
                    await self._library(call, start)(receive, send)
                    return
                if verdict == _UNCHANGED or head:
                    # (The app has that file, still held - or asks for no bytes of it:
                    # nothing to send.)
                    await opened.close()
                    if verdict == _UNCHANGED:
                        opened = Opened(304, own, None, _no_body)
                    else:
                        opened = Opened(opened.status, opened.headers, None, _no_body)
                going = goes_on()
            await self._serve(call, track, head, who, opened=opened, start=going)(receive, send)

        return reply

    def _library(self, call: RestCall, start: _Start | None = None) -> Reply:
        """The request as Navidrome answers it, with all its conditions: the library's
        copy (a failed ``If-Range`` the whole of it, ``If-Match`` its refusal). ``start``:
        the play it belongs to - a play followed notes it."""

        async def reply(receive: Receive, send: Send) -> None:
            response = await self._ask(
                call.http_method, call.raw_path, call.query, request_headers(call.headers),
                call.body,
            )  # fmt: skip
            if response is None:
                await _unreachable()(receive, send)
                self._missed(call, start, "Navidrome could not be reached")
                return
            headers, report = response_headers(response), None
            if start is not None and start[0] in self._traces:
                try:
                    report = _Followed(self, call, start, response.status_code, headers, None)
                except Exception as exc:  # (no trace then: the answer goes out all the same)
                    log.warning("a play's trace failed: %s", type(exc).__name__)
            await relay(response, receive, send, headers=headers, report=report)

        return reply

    def _continued(self, start: _Start, named: frozenset[str]) -> None:
        """The play ``start`` goes on with the add-ons' file the app named (``named``: its
        entity tags), though Shijhon did not know it as a play from the add-ons: its later
        ranges stay there (``_on_its_file``), each answer held to that file (``_serve``) -
        until the listener begins the song anew."""
        play, number = start
        found = self._plays.get(play)
        if found is None or found[0] != number:
            return  # (the listener began another play of the song meanwhile)
        if not found[1]:
            self._set_play(play, (number, True))
        self._named[play] = (number, named)

    def _held_to(self, call: RestCall, head: bool, start: _Start | None) -> frozenset[str]:
        """The file a later range's answer from the add-ons must be of, by its entity
        tags: the one its play went on with because the app named it (``_continued``).
        Empty: whatever file the play is held to otherwise. (What the request itself names
        is its conditions' matter: ``delivery/conditions.py``.)"""
        if head or start is None or self._starts(call, head):
            return frozenset()
        found = self._named.get(start[0])
        return found[1] if found is not None and found[0] == start[1] else frozenset()

    def _named_file(
        self, call: RestCall, track: Track, who: Listener, start: _Start, named: frozenset[str]
    ) -> Reply:
        """A later range of a song whose audio is in the library, from an app that names
        the file it holds, when Shijhon does not know the play as one from the add-ons.
        The library's file only when Navidrome's answer has one of those tags (it gives
        its audio none in 0.65.0) or is no audio at all; else the add-ons' file, as a play
        from there goes on (what Shijhon holds of it, its link, or a new link) - each
        answer held to the tags named; when that file is not to be had, the library's copy
        as the last resort (``_serve``'s ``fallback``)."""

        async def reply(receive: Receive, send: Send) -> None:
            if not self.deliverer.answered_with(track, named):
                response = await self._ask(
                    call.http_method, call.raw_path, call.query, request_headers(call.headers),
                    call.body,
                )  # fmt: skip
                if response is None:
                    await _unreachable()(receive, send)
                    return
                # Navidrome's 412: a condition on the tag failed for its copy (it gives its
                # audio no tag), so the file named is not the library's: the add-ons'.
                # Any other answer that is no audio (a refusal of the credentials, say) is
                # Navidrome's to give.
                mine = response.status_code not in (200, 206, 412)
                if mine or (response.status_code != 412 and response.headers.get("etag") in named):
                    await relay(response, receive, send)
                    return
                await response.aclose()
            log.info(
                "%r: a later range names the add-ons' file, not the library's: its play goes"
                " on with that file",
                track.title,
            )
            self._continued(start, named)
            # (The file named is one an add-on has as it is - Shijhon's own tags name its
            # files in final form, and are not looked for here: asked for as it is.)
            await self._serve(call, track, False, who, start=start, fallback=True, raw=True)(
                receive, send
            )

        return reply

    def _file_of(self, start: _Start | None) -> PlayFile | None:
        """The file the play ``start`` is of, once its first answer from the add-ons came."""
        if start is None:
            return None
        found = self._files.get(start[0])
        return found[1] if found is not None and found[0] == start[1] else None

    def _trace_of(self, start: _Start | None) -> PlayTrace | None:
        """What happens later in the play ``start``, when its start is followed."""
        if start is None:
            return None
        found = self._traces.get(start[0])
        return found[1] if found is not None and found[0] == start[1] else None

    def _follow(
        self, call: RestCall, start: _Start | None, result: Opened, starts: bool
    ) -> Report | None:
        """What notes the answer ``result`` of the play ``start`` for its entry in Recent
        starts, once its first bytes went out (``send_stream``): a client's start's first
        answer begins the play's trace on its entry (``Opened.routing``); a later answer of
        a play followed is added to it. None: nothing to note. Only references are taken
        here - nothing is worked out on the request's way to its answer."""
        if start is None or (
            (result.routing is None or not starts) and start[0] not in self._traces
        ):
            return None
        return _Followed(self, call, start, result.status, result.headers, result, starts)

    def _note(
        self, trace: PlayTrace, call: RestCall, answered: str, status: int = 0,
        audio: bool = False,
    ) -> Later:  # fmt: skip
        """A later request of the followed play ``trace``, as it was answered (``audio``:
        its first bytes of audio just went out - the time to them is noted)."""
        wanted = header(call.headers, b"range")
        parsed = ByteRange.parse(wanted or None)
        if parsed is not None and parsed.at_zero:
            what = "start again"
        elif parsed is not None and parsed.start is not None and parsed.start == trace.next:
            what = "resume"
        else:
            what = "seek"
        ranged = "bytes" if parsed is not None else "unreadable" if wanted else "none"
        return trace.add(
            Later(
                time.time(), ranged, parsed.start if parsed else None,
                parsed.end if parsed else None, what, answered, status=status,
                seconds=max(0.0, time.monotonic() - call.arrived) if audio else None,
            )
        )  # fmt: skip

    def _heard_first(
        self, start: _Start, result: Opened, headers: list[tuple[bytes, bytes]], call: RestCall
    ) -> None:
        """A play's first audio from the add-ons reached its client: what it is, for "now
        playing" (noted after its first bytes went out, nothing on their way)."""
        play, number = start
        pin = result.pin
        heard = (play[0][0], play[0][1], play[1])  # (account, client, song)
        self._heard.pop(heard, None)
        found = self._heard[heard] = _Heard(
            play, number, pin, result.kind, result.kbps, header(headers, b"content-type"),
            size=(pin.size if pin is not None else None) or _total_of(headers),
            length=result.length or (pin.length if pin is not None else None),
            at=time.monotonic(), started=call.arrived, address=request_address(call.headers),
        )  # fmt: skip
        while len(self._heard) > MAX_HEARD:
            del self._heard[next(iter(self._heard))]
        for (client, address), at in self._reports.get((heard[0], heard[2]), {}).items():
            self._link(found, client, address, at)

    def note_report(self, user: str, client: str, address: str, key: str) -> None:
        """The account's client (at ``address``) reports the song (its key) as playing: a
        play of it from the add-ons that its own client never reports for may be the one
        Navidrome's "now playing" entry of this client means (``_link``)."""
        now = time.monotonic()
        song = (user, key)
        said = self._reports.pop(song, {})
        said[(client, address)] = now
        self._reports[song] = said
        while len(self._reports) > MAX_HEARD:
            del self._reports[next(iter(self._reports))]
        for (account, _, played), found in self._heard.items():
            if account == user and played == key:
                self._link(found, client, address, now)

    @staticmethod
    def _link(found: _Heard, client: str, address: str, at: float) -> None:
        """A report of the play's song by ``client`` of its account: its own client's, or
        another client name's from the same address within ``LINK_SECONDS`` of the play's
        start - the same app, reporting under another name."""
        if client == found.play[0][1]:
            found.reported = True
        elif address and address == found.address and abs(at - found.started) <= LINK_SECONDS:
            found.players.add(client)

    def _not_heard(self, play: _PlayKey) -> None:
        """The listener's play ``play`` is over, or another play of the song began: its
        format is no longer theirs to show."""
        heard = (play[0][0], play[0][1], play[1])
        found = self._heard.get(heard)
        if found is not None and found.play == play:
            del self._heard[heard]

    def retire_heard(self, key: str) -> None:
        """The song (its key) is no longer a placeholder (its audio is in the library):
        what its plays from the add-ons sent is no longer shown."""
        for heard in [h for h in self._heard if h[2] == key]:
            del self._heard[heard]

    def hearing(self) -> bool:
        """Whether a listener's play from the add-ons may be playing (``now_playing``):
        plays not heard of for ``HEARD_SECONDS`` are forgotten first."""
        now = time.monotonic()
        while self._heard:
            oldest = next(iter(self._heard))
            if now - self._heard[oldest].at <= HEARD_SECONDS:
                break
            del self._heard[oldest]
        return bool(self._heard)

    def now_playing(
        self, user: str, client: str, key: str, seconds: float
    ) -> tuple[str, str, int] | None:
        """The real format of a listener's play of the song (its key) from the add-ons, by
        their account (as Navidrome names it, exactly) and client, while that play is their
        current one of it: its suffix as Navidrome names a file of it, the type it was sent
        as and its bitrate in kbit/s - as its first bytes told it, else the file's average
        over its measured length, else over ``seconds`` (the song's length as listed); 0:
        not known. None: no such play - it ended (another play of the song began) or never
        was, or its format is not known. Asks nothing of anyone."""
        heard = self._heard.get((user, client, key))
        if heard is None:
            # An app that streams under one client name and reports under another: the one
            # play of the song its report linked to this client name (``_link``), when the
            # play's own client never reported it.
            linked = [
                found
                for (account, _, played), found in self._heard.items()
                if account == user and played == key and not found.reported
                and client in found.players
            ]  # fmt: skip
            heard = linked[0] if len(linked) == 1 else None
        if heard is None or self._plays.get(heard.play) != (heard.number, True):
            return None
        pin = heard.pin
        kind = heard.kind or (pin.kind if pin is not None else None)
        if kind is None:
            return None
        kbps = heard.kbps or (pin.kbps if pin is not None else None)
        size = heard.size or (pin.size if pin is not None else None)
        length = heard.length or (pin.length if pin is not None else None) or seconds
        if kbps is None and size and length > 0:
            kbps = math.ceil(size * 8 / length / 1000)
        sent = heard.content_type.split(";")[0].strip().lower()
        kind_type = _TYPES.get(kind, sent)
        return kind, sent if sent.startswith("audio/") else kind_type, kbps or 0

    def _handed(self, call: RestCall, ctx: RequestContext, start: _Start) -> None:
        """A later request of a followed play left to Navidrome (its file is the library's
        now - kept exactly as it was served, say): its answer is noted as Navidrome's, the
        request and the answer as they are."""
        if start[0] not in self._traces or self._trace_of(start) is None:
            return
        if self._starts(call, ctx.head):
            return  # (a new play, not followed)

        def reported(status: int, headers: list[tuple[bytes, bytes]]) -> Report:
            return _Followed(self, call, start, status, headers, None)

        ctx.reported = reported

    def _missed(self, call: RestCall, start: _Start | None, why: BaseException | str) -> None:
        """A later request of a followed play that got no audio: why - in Shijhon's words,
        or an error's kind (noted once its reply was sent)."""
        trace = self._trace_of(start)
        if trace is None:
            return
        if isinstance(why, PinBroken):
            text = (
                "the add-on's links to the file answer no more"
                if formed.SPENT in str(why)
                else "the play's file was not to be had again"
            )
        elif isinstance(why, NoSource):
            text = "no add-on sent audio for it"
        elif isinstance(why, BaseException):
            text = type(why).__name__
        else:
            text = why
        self._note(trace, call, "").failed = text

    def _identify(self, start: _Start, result: Opened, *, anew: bool = False) -> None:
        """The play's first answer from an add-on's link, or from the audio held of a play
        Shijhon did not know (found again by what was known of its file): the play is of
        that file (its later answers, by other links to the same file, leave it so).
        ``anew``: the answer is the whole file as it is now, sent in place of a range of
        the file the app named - the play is of this one from here on."""
        if self._file_of(start) is not None and not anew:
            return
        capture = result.capture
        if result.pin is not None:
            file = PlayFile(
                result.pin,
                capture.representation if capture is not None else None,
                capture.dash_file if capture is not None else None,
                final=result.final,
            )
        elif result.file is not None:
            file = result.file
        else:
            return
        found = self._plays.get(start[0])
        if found is None or found[0] != start[1]:
            return  # (the listener began another play of the song meanwhile: its own file)
        self._files[start[0]] = (start[1], file)

    def _on_its_file(
        self, call: RestCall, ctx: RequestContext, who: Listener, track: Track
    ) -> bool:
        """Whether a request for a song whose audio is in the library continues the
        listener's play from the add-ons: a later range (not a HEAD) of a play that began
        there with the same format and bitrate asked for (a plain stream: none). It stays on
        the add-ons' file - the audio Shijhon holds of it, its link, or a new link to that
        file - never Navidrome's copy, which is another file."""
        if ctx.head or self._starts(call, ctx.head):
            return False
        play = (who, track.key, _processing(call))
        found = self._plays.get(play)
        # (Navidrome's copy is another file - tagged, perhaps another container: never the
        # same offsets of it. The add-ons' file comes from what Shijhon holds of it, its
        # link, or a new link to the same file.)
        return found is not None and found[1]

    def _playing(
        self, call: RestCall, who: Listener, track: Track, at: float | None = None
    ) -> bool:
        """Whether a download-first stream of the song is the song being played, not one
        the client fetches ahead of it: the song being played never waits
        behind them for a download turn. Without that rule (``ahead_window_seconds`` 0)
        nothing is told apart and every fetch waits its turn. A probe (HEAD) is no play (the
        client saying it plays the song still takes it out of the wait), and a later
        range only of a song being played from the add-ons (before, both went past
        the user's turns whatever they were). ``at``: its start, noted already."""
        if self.warm is None or self.ahead is None or self.ahead.window <= 0:
            return False
        if call.http_method == "HEAD":
            return False
        parsed = ByteRange.parse(header(call.headers, b"range") or None)
        if not (parsed is None or parsed.at_zero):
            return self.deliverer.played(track)
        since = self._noted(call, who, track.key) if at is None else at
        return self.ahead.current(who, track.key, since)

    async def _as_is(
        self,
        call: RestCall,
        ctx: RequestContext,
        track: Track,
        who: Listener,
        wanted: tuple[str, int],
        start: _Start | None = None,
        *,
        accept: Accept | None = None,
        convert: bool = False,
    ) -> _AsIs:
        """A stream for a format or bitrate the delivered audio already meets - its own
        format, at or below the bitrate - needs no converting: Navidrome serves such a file
        as it is, so this one is a plain stream from the add-ons. What is known of
        the song's audio decides at once when it needs converting (the play's link, also
        under its catalog track before the commit, or the representation it started
        with); otherwise the song is opened as for a plain stream - at byte zero, or a
        later range of a play known so - and the audio opened decides (a link replaced
        meanwhile too). Needing converting, or not told: download-first, which uses the
        link found - after a routing that found no audio, continuing it; a request
        that got no routing turn goes download-first as it did before.

        At byte zero the song is opened in the user's turn among their fetches, within the
        hour's allowance - a bulk sync's lookups are paced like its downloads - unless
        it is the song being played; its download-first fetch follows in that turn, reading
        on from the answer opened (kept in ``ctx`` for it: its link is not asked again). A
        request served as it is takes nothing from the allowance. ``accept``: the request's
        own test of the audio opened (``Deliverer.open``): what it refuses is passed over
        for the next add-on; none that does is a routing that found no audio.

        ``convert``: a stream that needs converting may be converted as the add-on's answer
        arrives (``delivery/converting.py``): opened as a plain stream's - from its start,
        whatever range it names, as Navidrome answers a fresh conversion - and answered by
        ffmpeg's output, a play outside the hour's allowance. What cannot be so goes
        download-first, as before."""
        converting: _Converted | None = ctx.kept.pop(_CONVERTED + track.key, None)
        if converting is not None:  # decided before its commit: streamed converted
            converting.taken = True
            return _AsIs(converting.run, converting.at, served=True, converted=True)
        if _KEPT + track.key in ctx.kept:
            return _AsIs()  # opened already in this request (before its commit): fetched
        head = ctx.head
        deliverer = self.deliverer
        pin = deliverer.pinned(track.song_id) or (
            deliverer.pinned(track.ref) if track.ref else None
        )
        known = pin.kind if pin is not None and pin.checked else None
        kbps = pin.kbps if known is not None and pin is not None else None
        if known is None and (seen := deliverer.known(track.song_id, track.ref)) is not None:
            known, kbps = seen.kind, seen.kbps
        # Navidrome's downsampling format matters only when no format is named.
        downsampling = await self._downsampling() if not wanted[0] else True
        parsed = ByteRange.parse(header(call.headers, b"range") or None)
        asked: Wanted | None = None  # what a conversion streamed is asked for
        # Opened from its start whatever range it names: a conversion is decided on the
        # whole file (Navidrome's fresh conversion ignores a range), and the range applies
        # only when it is served as it is.
        whole_file = False
        if known is not None and converted(wanted, known, kbps, downsampling):
            found = await self._conversion(call, who, wanted) if convert else "download-first"
            if isinstance(found, str):
                self._converting(track, wanted, known, kbps, found)
                return _AsIs()
            asked = found
            whole_file = parsed is not None
        elif known is None and convert and parsed is not None and not head:
            found = await self._conversion(call, who, wanted)
            if not isinstance(found, str):
                asked, whole_file = found, True
        at_zero = not head and (parsed is None or parsed.at_zero or whole_file)
        if not at_zero and known is None:
            return _AsIs()  # nothing read to tell by: download-first, as before
        opening = self._opening(
            call, track, head, who, accept=accept, play=self._file_of(start), whole=whole_file
        )
        turn: Turn | None = None
        # A song whose audio's format is known is a play - streamed converted, or as it
        # is - opened as a plain stream is: no turn among the user's downloads to wait for
        # (a download-first fetch, should its link have changed, takes one of its own).
        if at_zero and known is None:
            playing = self._playing(call, who, track, opening.at)
            turn = await ctx.closing.enter_async_context(
                self.download_first.turn(track.key, who[0], playing=playing)
            )
            if turn.waited:  # a repeat of a request of the song that fetched it: its outcome
                ctx.kept[_KEPT + track.key] = _Kept(turn)
                return _AsIs(at=opening.at)
            # The wait for the turn may have been long: what was so before it is looked at
            # again - the song's audio fetched meanwhile (Navidrome's to serve), its link
            # found, the client playing it now.
            # (Its row, read directly: an old ID of a release taken out has none, and must
            # not wait here for an add-back of it that is pending or was left half done -
            # its record plays it.)
            row = await self._row(track.song_id)
            if row is not None and row["state"] == "delivered":
                ctx.kept[_KEPT + track.key] = _Kept(turn)
                return _AsIs(at=opening.at)
            opening = self._opening(
                call, track, head, who, at=opening.at, accept=accept, play=self._file_of(start),
                whole=whole_file,
            )  # fmt: skip
        try:
            # (In its download turn it is as urgent at the add-ons' limits as that turn.)
            with pacing.urgent(turn.urgency) if turn is not None else contextlib.nullcontext():
                opened = await opening.open(Departure())
        except _NoTurn:  # no routing turn: download-first, as before (it has limits of its own)
            self._keep(ctx, track, turn)
            return _AsIs(at=opening.at)
        except (NoSource, PinBroken) as exc:
            if not at_zero:  # a later range of a play whose link failed: its answer
                return _AsIs(subsonic_error(call, 0, f"audio unavailable: {exc}"), opening.at)
            # No first bytes: download-first continues that routing (the source its wait cap
            # cut short first, then those it did not try) - Navidrome decides then.
            log.info("no audio to tell by (%s); download-first, continuing the routing", exc)
            self._keep(ctx, track, turn)
            return _AsIs(at=opening.at, resume=True)
        except Exception as exc:  # never a 500 for a placeholder
            log.warning("stream failed: %s", type(exc).__name__)
            return _AsIs(subsonic_error(call, 0, "audio unavailable"), opening.at)
        needs = converted(wanted, opened.kind, opened.kbps, downsampling)
        if needs and convert and (turn is not None or asked is not None):
            try:
                streamed = await self._streamed(call, track, who, wanted, opened, asked, opening)
            except Exception as exc:
                # Its audio broke off while its first bytes were read: download-first,
                # which continues the routing (the answer is this request's to close).
                with anyio.CancelScope(shield=True), contextlib.suppress(Exception):
                    await opened.close()
                log.info(
                    "%r: its audio broke off before it was told (%s); download-first",
                    track.title, type(exc).__name__,
                )  # fmt: skip
                self._keep(ctx, track, turn)
                return _AsIs(at=opening.at, resume=True)
            except BaseException:  # (canceled: the answer closed all the same)
                with anyio.CancelScope(shield=True), contextlib.suppress(Exception):
                    await opened.close()
                raise
            if isinstance(streamed, Run):
                self._converting(track, wanted, opened.kind, opened.kbps, None)
                return _AsIs(streamed, opening.at, served=True, converted=True)
            if isinstance(streamed, str):
                how = streamed
            else:
                needs = False  # (_AS_IT_IS: Navidrome's own decision on its first bytes)
        else:
            how = "download-first"
        if needs:
            self._converting(track, wanted, opened.kind, opened.kbps, how)
            # Its fetch reads on from here - from the add-on's file as it sent it, never
            # from a file in final form, which is what a client is sent, not what is
            # converted (``Deliverer.as_received``: the same answer of the add-on's).
            received = deliverer.as_received(opened) if whole(opened) else None
            if turn is not None and received is not None:
                self._keep(ctx, track, turn, received)
            else:  # a later range, a short probe: nothing to fetch on from
                await opened.close()
                self._keep(ctx, track, turn)
            return _AsIs(at=opening.at)
        if whole_file:
            # Served as it is after all: its range, opened anew (from the audio held of
            # it, or its link).
            await opened.close()
            reply = self._serve(call, track, head, who, start=start)
            return _AsIs(reply, opening.at, served=True)
        if at_zero:
            log.info(
                "%r needs no converting (%s at %s kbit/s for %s at %s): streamed as it is",
                track.title,
                opened.kind or "?",
                opened.kbps if opened.kbps is not None else "?",
                wanted[0] or "any format",
                wanted[1] or "any bitrate",
            )
        reply = self._serve(call, track, head, who, opening=opening, opened=opened, start=start)
        return _AsIs(reply, opening.at, served=True)

    @staticmethod
    def _keep(
        ctx: RequestContext, track: Track, turn: Turn | None, opened: Opened | None = None
    ) -> None:
        """The request's download-first fetch of the song follows: in ``turn``, reading on
        from ``opened`` (closed with the request if nothing reads it)."""
        if opened is not None:
            ctx.closing.push_async_callback(opened.close)
        if turn is not None:
            ctx.kept[_KEPT + track.key] = _Kept(turn, opened)

    @staticmethod
    def _converting(
        track: Track, wanted: tuple[str, int], kind: str | None, kbps: int | None,
        why: str | None,
    ) -> None:  # fmt: skip
        """The log line of a stream that needs converting, with the path it takes: streamed
        converted (``why`` None), else download-first and why."""
        log.info(
            "%r needs converting (%s at %s kbit/s for %s at %s): %s",
            track.title,
            kind or "?",
            kbps if kbps is not None else "?",
            wanted[0] or "any format",
            wanted[1] or "any bitrate",
            "streamed converted" if why is None
            else why if why == "download-first" else f"download-first ({why})",
        )  # fmt: skip

    async def _downsampling(self) -> bool:
        """Whether Navidrome converts a request for a lower bitrate that names no format
        (its ``DefaultDownsamplingFormat`` is set, its default "opus"), remembered for ten
        minutes; unknown: yes (the request goes download-first, as before)."""
        return await self._downsampling_format() != ""

    async def _downsampling_format(self) -> str | None:
        """Navidrome's ``DefaultDownsamplingFormat`` ("": none), remembered for ten
        minutes; None: not known."""
        now = time.monotonic()
        if self._downsampled is None or self._downsampled[0] < now:
            config = await self.navidrome.config()
            settings = config.get("config") if isinstance(config, dict) else None
            value = (
                settings.get("DefaultDownsamplingFormat") if isinstance(settings, dict) else None
            )
            self._downsampled = (now + 600, value if isinstance(value, str) else None)
        return self._downsampled[1]

    async def _conversion(
        self, call: RestCall, who: Listener, wanted: tuple[str, int]
    ) -> Wanted | str:
        """What a stream that needs converting asks of a conversion streamed as its audio
        arrives (``delivery/converting.py``), or why it goes download-first."""
        conversions = self.conversions
        if conversions is None or call.name != "stream":
            return "download-first"
        downsampling = await self._downsampling_format() if not wanted[0] else None
        return await conversions.wanted(call, who[0], wanted, downsampling)

    def _held_bitrate(self, track: Track, file: PlayFile) -> int | None:
        """A held file's bitrate as Navidrome would read it (``conversion_source``), from its
        first bytes held; None: not told by them. (An M4A's is not among what its first
        answer told, and a FLAC's was counted with its tags.)"""
        for size in (64 * 1024, PEEK_BYTES):
            held = self.deliverer.held_start(track, file, size)
            if held is None:
                return None
            head, total = held
            found = conversion_source.read(head, total, len(head) >= total)
            if isinstance(found, conversion_source.Source):
                return found.kbps
            if found is not conversion_source.MORE:
                return None
        return None

    async def _representation(self, call: RestCall) -> tuple[tuple[str, int] | None, bool]:
        """The format and bitrate a stream asks for (``requested_processing``) and whether
        Navidrome has a downsampling format (asked only when no format is named)."""
        wanted = requested_processing(call)
        downsampling = await self._downsampling() if wanted is not None and not wanted[0] else True
        return wanted, downsampling

    async def _streamed(
        self,
        call: RestCall,
        track: Track,
        who: Listener,
        wanted: tuple[str, int],
        opened: Opened,
        asked: Wanted | None,
        opening: _Opening,
    ) -> Run | str | object:
        """A stream that needs converting, converted as the add-on's answer ``opened``
        arrives - the whole file from its start, the answer a plain stream of the song
        would have been sent - or why it goes download-first: what the request asks
        (``asked``, else looked at now), the audio's first bytes, a free place among the
        conversions. ``_AS_IT_IS``: Navidrome's own decision on those bytes (TagLib's
        bitrate) serves the file as it is - a plain stream.

        Its answer holds and reads on that answer as a plain stream's
        (``delivery/retain.py``). Its later requests are conversions of their own; the
        listener's play of the song as it is goes on with this file (``began``): a later
        range of it is held to the original this conversion was made of, whatever file
        another listener's play is of."""
        conversions = self.conversions
        assert conversions is not None
        if not whole(opened):
            return "not the whole file"
        if asked is None:
            found = await self._conversion(call, who, wanted)
            if isinstance(found, str):
                return found
            asked = found
        span = _span(opened.status, opened.headers)
        size = span[1] + 1 if span is not None and span[1] is not None else None
        source = await self._source_of(opened, size, track)
        if isinstance(source, str):
            return source
        downsampling = await self._downsampling_format() if not wanted[0] else None
        decided = converts(wanted[0], wanted[1], source, downsampling)
        if decided is None:
            return "its bitrate is not known well enough for Navidrome's decision"
        if not decided:
            return _AS_IT_IS
        planned = plan(asked, source, conversions.ffmpeg or "ffmpeg")
        if planned is None:
            return "its bitrate is not known well enough for the conversion's"
        # (The library file's length, as Navidrome would read it; else the placeholder's.)
        duration = source.seconds if source.seconds is not None else duration_of(track.duration_ms)
        length = content_length(duration, planned.bitrate) if asked.estimate else None
        response = conversion_headers(planned.format, duration, length)
        at = opening.at
        playing = self._playing(call, who, track, at)
        # Its place among the listener's starts of the song, as of now: a start that comes
        # while it waits for its first bytes is newer, and keeps its own file.
        generation = next(self._play_numbers)
        log.info(
            "%r: streamed as %s at %s kbit/s (%s from %s at %s kbit/s)",
            track.title, planned.format, planned.bitrate or "the encoder's",
            " ".join(planned.arguments[1:]), source.container, source.kbps or "?",
        )  # fmt: skip

        def source_body() -> tuple[Any, Callable[[], Awaitable[None]]]:
            # It goes to a client, converted: held and read on as a plain stream's answer
            # (its file in final form, kept in the library as such when it is complete).
            body, close = opened.body, opened.close
            if opened.capture is not None and opened.status in (200, 206):
                opened.capture.accept(track)
                if span is not None and body is not None:
                    following = opened.capture.read_on(body, close, *span)
                    if following is not None:
                        body, close = following
            return body, close

        def began() -> None:
            if self.warm is not None:
                self.warm.started(who, track, at)
            # The listener's play of the song as it is goes on with this original: a later
            # range of it stays on this file, through eviction and renewal - unless a newer
            # start of it came meanwhile.
            plain: _PlayKey = (who, track.key, None)
            current = self._plays.get(plain)
            if current is not None and current[0] > generation:
                return
            self._drop_play(plain)
            self._set_play(plain, (generation, True))
            self._identify((plain, generation), opened)
            while len(self._plays) > MAX_PLAYS:
                self._drop_play(next(iter(self._plays)))

        async def fallback(receive: Receive, send: Send) -> None:
            # ffmpeg did not start, or produced no audio, before its first bytes went out:
            # download-first, then Navidrome converts (a catalog song: its placeholder,
            # committed by then), as urgent as the request was.
            song_id = track.song_id
            if track.ref is not None and track.ref == track.song_id:
                row = await self.store.fetchone(
                    "SELECT song_id FROM placeholders WHERE track_ref = ?", [track.ref]
                )
                song_id = str(row["song_id"]) if row is not None else song_id
            failure = await self.download_first.ensure(song_id, who[0], playing=playing)
            if failure is None:
                swapped = call.rewritten(lambda k, v: song_id if k == "id" else None)
                await self._library(swapped)(receive, send)
            else:
                await subsonic_error(call, 0, f"audio unavailable: {failure}")(receive, send)

        release = conversions.reserve()
        if release is None:
            return f"{conversions.limit} conversions run already"
        try:
            return conversions.run(
                planned,
                response,
                source_body,
                opened.close,
                size,
                release,
                duration=duration,
                length=length,
                title=track.title,
                began=began,
                fallback=fallback,
                background=self.deliverer.background,
            )
        except BaseException:  # (its place given back: nothing owns it)
            release()
            raise

    async def _source_of(
        self, opened: Opened, size: int | None, track: Track
    ) -> conversion_source.Source | str:
        """The source of a conversion from the first bytes of the answer ffmpeg is fed (the
        song in final form: its audio's layout is the add-on's file's, its tags the
        library's), read until they tell (``PEEK_BYTES`` at most); ffmpeg reads them
        again."""
        body = opened.body
        if body is None:
            return "no audio to convert"
        taken: list[bytes] = []
        head = bytearray()
        ended = False
        while True:
            found = conversion_source.read(bytes(head), size, ended)
            if found is not conversion_source.MORE or ended or len(head) >= PEEK_BYTES:
                break
            try:
                chunk = await body.__anext__()
            except StopAsyncIteration:
                ended = True
                continue
            taken.append(chunk)
            head += chunk

        async def again() -> AsyncIterator[bytes]:
            for chunk in taken:
                yield chunk
            if not ended:
                async for chunk in body:
                    yield chunk

        opened.body = again()
        if isinstance(found, conversion_source.Source):
            return found
        if isinstance(found, str):
            return found
        return "its first bytes do not tell enough of it"

    async def _settled(self, row: Any) -> Any:
        """A placeholder's row for a verified caller, its use recorded: a placeholder used
        once is never taken out as unused, and delivered audio - not in the middle of
        a revert, its use recorded under the song's lock - stays a while longer."""
        if row["state"] != "delivered":
            await self.download_first.used(row["song_id"])
            return row
        return await self.download_first.settled(row["song_id"], used=True)

    async def _backing(self, row: Any) -> str | None:
        """The owned song a placeholder plays, while it is in the library. While its file is
        missing the add-ons play the track; one Navidrome no longer knows is cleared."""
        if row is None or not row["backing_song_id"]:
            return None
        backing = str(row["backing_song_id"])
        state = "here" if self.recordings is None else await self.recordings.present(backing)
        if state == "here":
            return backing
        if state == "gone":
            await self.store.execute(
                "UPDATE placeholders SET backing_song_id = NULL WHERE backing_song_id = ?",
                [backing],
            )
            log.info("an owned song backing placeholders is gone; the add-ons play them again")
        return None

    def _opening(
        self,
        call: RestCall,
        track: Track,
        head: bool,
        who: Listener,
        *,
        resume: bool = False,
        at: float | None = None,
        accept: Accept | None = None,
        play: PlayFile | None = None,
        whole: bool = False,
        raw: bool = False,
    ) -> _Opening:
        """How a plain stream from the add-ons is opened: in the user's turn when it routes,
        a play first and its fetches ahead one at a time; its start is noted
        (``at``: noted already, then). Every plain stream that looks a song up at the
        add-ons takes one of the user's turns: a probe (HEAD) of a song without a
        link one of the lookups', like a GET - as a later range of a song never played; a
        later range of a play whose link is gone one of the plays'. ``accept``: the
        request's own test of the audio (``Deliverer.open``). ``whole``: the whole file,
        whatever range the request names (its ``If-Range`` names another file). ``raw``:
        the add-on's file as it is, never in final form (``Deliverer.open``)."""
        range_header = None if whole else header(call.headers, b"range") or None
        if call.name == "download":
            parsed = ByteRange.parse(range_header)
            starts = not head and (parsed is None or parsed.at_zero)

            async def download(departure: Departure) -> Opened:
                cap = self.deliverer.settings.max_wait_seconds
                if parsed is not None and not parsed.at_zero:
                    cap = min(cap, self.deliverer.settings.seek_timeout_seconds)
                opened: Opened | None = None
                try:
                    with anyio.fail_after(cap):
                        # Only a new download takes the user's turn and allowance.
                        # The bulk lease bounds upstream HEAD and continuation work.
                        context = (
                            self.download_first.turn(track.key, who[0])
                            if starts
                            else contextlib.nullcontext(Turn())
                        )
                        async with context as turn:
                            if departure.at is not None:
                                raise _NoTurn(["the client left while waiting for a download turn"])
                            turn.decided("the download could not open its audio")
                            with pacing.urgent(turn.urgency):
                                bulk = self.download_first.bulk
                                if bulk is not None:
                                    opened = await bulk.open(
                                        track,
                                        who[0],
                                        range_header=range_header,
                                        head=head,
                                        accept=accept,
                                    )
                                else:
                                    opened = await self.deliverer.open(
                                        track, range_header, head=head, download=True, heard=False,
                                        accept=accept, departure=departure,
                                    )  # fmt: skip
                            turn.spent = starts and opened.status in (200, 206)
                            turn.decided(
                                "the download streamed audio without preparing a library file"
                            )
                            if turn.waiting is not None:
                                # A stream waiting for this opening must acquire its own
                                # turn: the download has no prepared file to share.
                                turn.waiting.detached = True
                        # The user's slot ends at open; the bulk lease owns the transfer.
                        return opened
                except _Changed:

                    async def closed() -> None:
                        pass

                    return Opened(412, [(b"content-length", b"0")], None, closed)
                except (TimeoutError, Limited) as exc:
                    if opened is not None:
                        with anyio.CancelScope(shield=True):
                            await opened.close()
                    reason = (
                        exc.reason if isinstance(exc, Limited) else "the download wait cap elapsed"
                    )
                    raise _NoTurn([reason]) from None

            return _Opening(download, False, 0.0)
        parsed = ByteRange.parse(range_header)
        starts = not head and (parsed is None or parsed.at_zero)
        if at is None:
            at = self._noted(call, who, track.key) if self.warm and starts else 0.0
        cold = self.deliverer.pinned(track.song_id) is None  # it is looked up at the add-ons
        routes = starts and cold
        gate = self.ahead if routes else None
        current = gate is None or gate.current(who, track.key, at)

        async def routed(
            departure: Departure, waited: float = 0.0, purpose: str = "play", playing: bool = False
        ) -> Opened:
            """The routing, in one of the user's turns when it looks the song up (a routing
            limit per user; ``playing``: the song being played, told apart from fetches ahead,
            takes one of the plays' turns - as does a song the client says it plays, also
            while this waits: it is then routed as a play). The wait for a turn
            counts in the client's wait cap and ends with it; a client that left meanwhile
            gets no routing."""
            if not cold or self.limits is None:
                return await self.deliverer.open(
                    track, range_header, head=head, purpose=purpose, waited=waited,
                    departure=departure, resume=resume, accept=accept, play=play, raw=raw,
                )  # fmt: skip
            settings = self.deliverer.settings
            cap = settings.max_wait_seconds - waited
            # The client says it plays this song (a report, a saved queue - also one that
            # comes while the lookup waits for its turn): never behind its fetches.
            listening = self.warm.listening if self.warm is not None else None
            said = listening is not None and listening.current_for(who[0]) == track.key
            # A later range of a play whose link is gone is the song being played too; of a
            # song never played, a lookup like a probe's. Either has a seek's time in all,
            # the wait for its turn included.
            later = parsed is not None and not parsed.at_zero
            seeking = later and not head and self.deliverer.played(track)
            first = playing or said or seeking
            if later:
                cap = min(cap, settings.seek_timeout_seconds)
            if first:  # its probes waiting for a turn go with it (the song's one routing)
                self.limits.promote(who[0], track.key)
            try:
                async with self.limits.routing(
                    who[0], wait=cap, queue=not first, key=track.key
                ) as turn:
                    if departure.at is not None:
                        raise _NoTurn(["the client left while waiting for a turn"])
                    if listening is not None and listening.current_for(who[0]) == track.key:
                        purpose = "play"  # (a fetch ahead no more: fallbacks and all)
                        first = True
                    # At the add-ons' limits: the song being played first - also when
                    # the caller set a lower urgency before it was known to be (a queued
                    # stream the client then plays); a probe, or a later range of a song
                    # never played, after every play.
                    outer, level = pacing.current(), None
                    if outer is not None and first:
                        outer.raise_to(pacing.PLAY)
                    elif outer is None and not starts:
                        level = pacing.PLAY if first else pacing.QUEUED
                    budget = max(0.1, settings.seek_timeout_seconds - turn) if later else None
                    with pacing.urgent(level) if level is not None else contextlib.nullcontext():
                        return await self.deliverer.open(
                            track, range_header, head=head, purpose=purpose, budget=budget,
                            waited=waited + turn, departure=departure, resume=resume,
                            accept=accept, play=play, raw=raw,
                        )  # fmt: skip
            except Limited as exc:
                log.info("no audio for %r: %s", track.title, exc.reason)
                raise _NoTurn([exc.reason]) from None

        async def open_it(departure: Departure) -> Opened:
            if gate is None:
                return await routed(departure)
            # Only while fetches ahead are told apart does a play as such skip the user's
            # turns (a song the client reports as playing does either way).
            told_apart = gate.window > 0
            if current:  # the song being played: first, routed as always
                async with gate.playing(who):
                    return await routed(departure, playing=told_apart)
            async with gate.turn(who, track.key) as turn:  # a fetch ahead
                if turn.promoted:  # the client says it plays it now: a play being opened
                    async with gate.playing(who):
                        return await routed(departure, turn.waited, "play", told_apart)
                purpose = "alone" if turn.alone else "ahead"
                return await routed(departure, turn.waited, purpose, False)

        return _Opening(open_it, starts, at)

    def _serve(
        self,
        call: RestCall,
        track: Track,
        head: bool,
        who: Listener,
        *,
        resume: bool = False,
        http_errors: bool = False,
        opening: _Opening | None = None,
        opened: Opened | None = None,
        start: _Start | None = None,
        fallback: bool = False,
        raw: bool = False,
    ) -> Reply:
        """A plain stream from the add-ons. ``http_errors``: no audio is an HTTP error, not
        a Subsonic one (``getTranscodeStream``, as Navidrome answers it). ``opened``: its
        answer, opened already (by ``opening``). ``start``: the listener's play it belongs to
        (``_starting``), noted as one at the add-ons once its first bytes are sent.
        ``fallback``: a song whose audio is in the library - when the file the play is of is
        not to be had, the library's copy as the last resort (``_library``), not a refusal
        or an error."""
        if opening is None:
            opening = self._opening(
                call, track, head, who, resume=resume, play=self._file_of(start), raw=raw
            )
        starts, at = opening.starts, opening.at
        named = self._held_to(call, head, start)
        ranged = bool(header(call.headers, b"range"))
        conditional = ranged and bool(header(call.headers, b"if-range").strip())

        async def refused(receive: Receive, send: Send, why: str) -> None:
            # The file the app holds is not to be had. In the library: its copy - the app
            # reads one broken answer and loads the song anew, where a refusal would leave
            # its cache asking for that file again and again. Else no other file's bytes at
            # its offsets, and no answer its cache could take for a file (a 200).
            log.info(
                "%r: the file an app holds of it is not to be had (%s)%s",
                track.title, why, ": the library's copy" if fallback else "",
            )  # fmt: skip
            if fallback:
                if start is not None and self._plays.get(start[0]) == (start[1], True):
                    self._set_play(start[0], (start[1], False))  # (the library's file now)
                await self._library(call, start)(receive, send)
                return
            await send_bytes(send, 412, b"Precondition Failed\n", _HTTP_ERROR)

        # Why a later request of a followed play got no audio: noted once its reply was
        # sent (``reply``), nothing on its way to it.
        missed: BaseException | str | None = None

        async def answer(receive: Receive, send: Send) -> None:
            nonlocal missed
            # A client that leaves before its first byte is noted (the routing goes on: its
            # result serves the next request for the song).
            departure = Departure()
            outcome: list[Opened | BaseException] = []

            async def watch() -> None:
                while (await receive())["type"] != "http.disconnect":
                    pass
                departure.at = self.deliverer.clock()

            if opened is not None:
                outcome.append(opened)
            else:
                async with anyio.create_task_group() as tg:
                    tg.start_soon(watch)
                    try:
                        outcome.append(await opening.open(departure))
                    except Exception as exc:
                        outcome.append(exc)
                    tg.cancel_scope.cancel()

            async def whole_file() -> Opened | BaseException:
                """The whole file as it is now, whatever range was asked for."""
                again = self._opening(call, track, head, who, at=at, whole=True)
                try:
                    return await again.open(departure)
                except Exception as exc:
                    return exc

            result = outcome[0]
            anew = False
            if (
                isinstance(result, PinBroken)
                and conditional
                and not fallback
                and self._file_of(start) is not None
            ):
                # The file the play is of is not to be had again, and the request says
                # what it wants then (``If-Range``): the whole file as it is now.
                result, anew = await whole_file(), True
            while True:
                if start is not None and (
                    isinstance(result, BaseException) or departure.at is not None
                ):
                    self._unanswered(start)  # (a new start: the earlier play goes on)
                    lost = isinstance(result, (NoSource, PinBroken))
                    if departure.at is not None:
                        missed = "the client left before its answer"
                    elif isinstance(result, BaseException) and not (lost and fallback):
                        missed = result  # (else the library's copy: noted there)
                if isinstance(result, BaseException) and http_errors:
                    if not isinstance(result, (NoSource, PinBroken)):
                        log.warning("stream failed: %s", type(result).__name__)
                    await send_bytes(send, 500, b"Internal Server Error\n", _HTTP_ERROR)
                    return
                if isinstance(result, (NoSource, PinBroken)):
                    if named or fallback:
                        await refused(receive, send, str(result) or "no audio")
                        return
                    if not starts and formed.SPENT in str(result):
                        # A later range of a song whose links answer no more, and no new
                        # one could be had: an HTTP error before any header of audio,
                        # never a body an app would take for the file's bytes.
                        log.info("%r: its links answer no more: %s", track.title, result)
                        await send_bytes(send, 503, b"Service Unavailable\n", _HTTP_ERROR)
                        return
                    await subsonic_error(call, 0, f"audio unavailable: {result}")(receive, send)
                    return
                if isinstance(result, BaseException):  # never a 500 for a placeholder
                    log.warning("stream failed: %s", type(result).__name__)
                    await subsonic_error(call, 0, "audio unavailable")(receive, send)
                    return
                if departure.at is not None:  # nobody to send it to
                    await result.close()
                    return
                if result.status not in (200, 206, 416):
                    break
                tag = conditions.strong(_entity_tag(result.headers))
                if named and tag not in named:
                    # The add-ons' answer is another file than the one the play went on
                    # with because the app named it (a range refused as past its end
                    # too: by another file's size, or by one that cannot be told).
                    await result.close()
                    why = f"the add-ons' file is {tag or 'one without a tag'}"
                    if not fallback:
                        missed = "the add-ons' file is not the one the app named"
                    await refused(receive, send, why)
                    return
                # The request's conditions, against the file this answer is of
                # (``delivery/conditions.py``): the same for every answer, and before
                # its range is looked at - a range that cannot be met is told so (416)
                # only when the conditions let the request get that far.
                verdict = conditions.evaluate(
                    call.headers, tag, ranged=ranged and not anew, method=call.http_method
                )
                if verdict == conditions.PROCEED:
                    break
                if verdict == conditions.WHOLE and result.status == 200 and not fallback:
                    break  # (the whole file already: an answer of a size not told, say)
                await result.close()
                if verdict == conditions.NOT_MODIFIED:
                    # The app has the very file this answer is of - also when the song's
                    # audio is in the library and its play goes on with an earlier file:
                    # that file's own answer, never the library's.
                    kept = [(k, v) for k, v in result.headers if k == b"etag"]
                    # (By the file it is of: where it came from stays told.)
                    result = Opened(
                        304, kept, None, _no_body, result.source, pin=result.pin,
                        relinked=result.relinked,
                    )  # fmt: skip
                    break
                if fallback:
                    # (A song whose audio is in the library: what is not this earlier
                    # file's to answer is the library's - Navidrome's, conditions and all.)
                    await refused(receive, send, "the request's conditions name another file")
                    return
                if verdict == conditions.FAILED:
                    missed = "its conditions name another file"
                    await send_bytes(send, 412, b"Precondition Failed\n", _HTTP_ERROR)
                    return
                # ``If-Range`` names another file than this one: the whole file.
                result, anew = await whole_file(), True
            body, close = result.body, result.close
            if result.capture is not None and result.status in (200, 206):
                # It goes to a client: its bytes are held - and once the whole file is
                # there, while songs are kept, it replaces the song's placeholder - and an
                # answer that goes to the file's end is read on to it while the client keeps
                # its connection, the client fed from the file (``delivery/retain.py``).
                result.capture.accept(track)
                span = _span(result.status, result.headers)
                if span is not None and body is not None:
                    following = result.capture.read_on(body, close, *span)
                    if following is not None:
                        body, close = following
            if start is not None and result.status in (200, 206):
                self._began(start)
                self._identify(start, result, anew=anew)
            if self.warm is not None and starts:
                self.warm.started(who, track, at)
            try:
                report = self._follow(call, start, result, starts)
            except Exception as exc:  # (no trace then: the answer goes out all the same)
                log.warning("a play's trace could not be begun: %s", type(exc).__name__)
                report = None
            await send_stream(
                receive, send, result.status, result.headers, body, close, report=report
            )

        async def reply(receive: Receive, send: Send) -> None:
            try:
                await answer(receive, send)
            finally:
                if missed is not None:
                    self._missed(call, start, missed)

        return reply

    # --- download-first paths ----------------------------------------------------------

    async def download(self, call: RestCall, ctx: RequestContext) -> HandlerResult:
        ident = call.get("id")
        if not ident:
            return None
        row = await self.placeholder(ident, ctx)
        if row is None:
            # Albums, artists and playlists are downloaded as archives; inspecting one is
            # work (also with no placeholder yet: the first may be written while Navidrome
            # lists it).
            if await ctx.caller() is None:
                return None
            song = None
            with contextlib.suppress(NavidromeError):
                song = await self.navidrome.song(ident)
            if song is None:
                return self._archive(call, ident)
            if self.engine.writing():  # (written while Navidrome was asked: looked at again)
                row = await self.placeholder(ident, ctx)
            if row is None:
                if (going := await self._going_on(call, ctx, ident)) is not None:
                    return going
                low = await self._below(ctx, ident)
                if low is not None:  # its file is below the listener's minimum: the add-ons
                    return await self._from_addons(call, ctx, low[0], low[1].track(), low[2])
                return None  # a song that is no placeholder: Navidrome's to serve
        caller = await ctx.caller()  # before any work for the placeholder
        if caller is None:
            return None
        row = await self._settled(row)
        if row is None:
            return None
        if row["state"] == "delivered":
            going = await self._going_on(call, ctx, row["song_id"], track_of(row))
            if going is not None:
                return going
            low = await self._below(ctx, row["song_id"])
            if low is None:
                return None
            return await self._from_addons(call, ctx, caller, track_of(row), low[2])
        if (backing := await self._backing(row)) and await self._stands_in(caller, backing):
            return self._swap(call, "id", {row["song_id"]: backing})
        failure = await self.download_first.ensure(row["song_id"], caller.username, bulk=True)
        if failure is None:
            return None
        return subsonic_error(call, 0, f"download unavailable: {failure}")

    def _archive(self, call: RestCall, ident: str) -> Reply:
        """An album's, artist's or playlist's archive: refused when it would hold silent
        placeholders, else forwarded - with no new placeholders moving into the library
        from the check until Navidrome's answer starts (Navidrome 0.65.0 lists an archive's
        songs before its first byte), and after the writes under way."""

        async def reply(receive: Receive, send: Send) -> None:
            refused: Reply | None = None
            response: httpx.Response | None = None
            async with self.engine.listing(wait=WRITE_WAIT_SECONDS) as ended:
                if not ended:
                    refused = _being_written(call)
                elif await self._collection_with_silence(ident):
                    refused = subsonic_error(
                        call,
                        0,
                        "downloading a whole album, artist or playlist with catalog tracks"
                        " is not supported",
                    )
                else:
                    headers = request_headers(call.headers)
                    response = await self._ask(
                        call.http_method, call.raw_path, call.query, headers, call.body
                    )
            if response is not None:
                await relay(response, receive, send, head=call.http_method == "HEAD")
            else:
                await (refused or _unreachable())(receive, send)

        return reply

    async def _ask(
        self,
        method: str,
        raw_path: bytes,
        query: bytes,
        headers: list[tuple[bytes, bytes]],
        body: bytes | None,
    ) -> httpx.Response | None:
        """Navidrome's answer as far as its headers, as the proxy forwards a request; None:
        unreachable, or no answer within ``LISTING_ANSWER_SECONDS`` (new placeholders wait
        for it)."""
        try:
            with anyio.fail_after(LISTING_ANSWER_SECONDS):
                return await self.upstream.send(method, raw_path, query, headers, body)
        except (httpx.HTTPError, TimeoutError) as exc:
            log.warning("navidrome unreachable: %s", type(exc).__name__)
            return None

    async def _may_hold_placeholders(self, *, delivered: bool = False) -> bool:
        """Whether any silent placeholder (``delivered``: or delivered audio) exists, or new
        placeholders are being written."""
        if self.engine.writing():
            return True
        states = "('placeholder', 'delivered')" if delivered else "('placeholder')"
        found = await self.store.fetchone(
            f"SELECT 1 FROM placeholders WHERE state IN {states} LIMIT 1"  # noqa: S608
        )
        return found is not None

    async def _collection_with_silence(self, ident: str) -> bool:
        """Whether an archive of ``ident`` (an album, an artist, a playlist) would hold a
        silent file: a placeholder's, by its row - or, while writes are unfinished (files
        left half written, swaps a stop interrupted), a file no row tells of. Then the
        collection's songs are listed, a song with an interrupted swap is put right first,
        and what cannot be listed is not forwarded."""
        unfinished = self.engine.left() or bool(self.engine.interrupted())
        album_ids = [ident]
        try:
            album_ids += await self._artist_albums(ident, strict=unfinished)
        except NavidromeError:
            return True
        marks = ",".join("?" * len(album_ids))
        album = await self.store.fetchone(
            "SELECT 1 FROM placeholders p JOIN releases r ON p.release_ref = r.ref"  # noqa: S608
            f" WHERE p.state = 'placeholder' AND (r.album_id IN ({marks})"
            f" OR r.owned_album_id IN ({marks})) LIMIT 1",
            album_ids * 2,
        )
        if album is not None:
            return True
        if unfinished:
            for album_id in album_ids:
                try:
                    listed = await self.navidrome.songs_of_album(album_id)
                except NavidromeError:
                    return True  # not known what it holds: not forwarded
                if await self._unfinished_among(listed):
                    return True
        try:
            songs = await self.navidrome.playlist_song_ids(ident)
        except NavidromeError as exc:
            # Not a playlist (or not visible): nothing to guard - unless that is not known.
            return unfinished and exc.status != 404
        if await self.silent_among(songs):
            return True
        return unfinished and await self._unfinished_among([{"id": s} for s in songs])

    async def _artist_albums(self, ident: str, *, strict: bool) -> list[str]:
        """The albums of the artist ``ident`` (none: not an artist); ``strict``: raises
        :class:`NavidromeError` when Navidrome could not say."""
        if not strict:
            return await self.navidrome.artist_album_ids(ident)
        try:
            artist = await self.navidrome.subsonic("getArtist", [("id", ident)])
        except NavidromeError as exc:
            if exc.code == 70:  # "not found": not an artist
                return []
            raise
        albums = (artist.get("artist") or {}).get("album") or []
        return [str(a["id"]) for a in albums if isinstance(a, dict) and "id" in a]

    async def _unfinished_among(self, songs: list[dict[str, Any]]) -> bool:
        """Whether one of the songs (Navidrome's records: ``id``, and ``path`` when known)
        is a file left half written, or its swap a stop interrupted cannot be put right
        now - or it cannot be told. A song with an interrupted swap is put right first."""
        left, interrupted = self.engine.left_paths(), self.engine.interrupted()
        ids = [str(song["id"]) for song in songs]
        if left and await self._left_among(ids, {str(s["id"]): s for s in songs if "path" in s}):
            return True
        for song_id in ids:
            if song_id in interrupted:
                try:
                    await self.download_first.settled(song_id)
                except Unsettled:
                    return True
        return False

    async def _left_among(
        self, song_ids: list[str], known: dict[str, dict[str, Any]] | None = None
    ) -> bool:
        """Whether one of the songs is a placeholder left half written (no row names it, its
        file may still be there) - or cannot be told from one. Navidrome is asked (for
        the songs not in ``known``) only while such files wait to be taken out."""
        left = self.engine.left_paths()
        if not left:
            return False
        recorded = set(await self.silent_among(song_ids))
        recorded |= set(await self.silent_among(song_ids, state="delivered"))
        for song_id in song_ids:
            if song_id in recorded:
                continue
            song = (known or {}).get(song_id)
            if song is None:
                try:
                    song = await self.navidrome.song(song_id)
                except NavidromeError:
                    return True
            if song is not None and str(song.get("path")) in left:
                return True
        return False

    async def transcode(self, call: RestCall, ctx: RequestContext) -> HandlerResult:
        """``getTranscodeDecision``/``getTranscodeStream`` (the OpenSubsonic transcoding
        extension): download-first, so that Navidrome decides from the real file and signs
        its decision against it - except at original quality: a decision that
        asks for no bitrate limit and that Navidrome answers with direct play is answered at
        once (the client then streams the file as it is: a plain stream from the add-ons,
        like ``format=raw``), and a transcode stream whose decision was direct play is a
        plain stream. A song with its own file - owned, or a catalog song's delivered
        audio - is Navidrome's, unless the file is below the listener's minimum
        (``_below_minimum``)."""
        if call.get("mediaType") != "song":
            return None  # Navidrome's own answer (only songs; the parameter is required)
        ident = call.get("mediaId") or ""
        row = await self.placeholder(ident, ctx)
        if row is None:
            if (going := await self._going_on(call, ctx, ident)) is not None:
                return going
            low = await self._below(ctx, ident)
            if low is None:
                return None  # Navidrome's file, with nothing more asked
            return await self._below_minimum(call, ctx, low[0], low[1].track(), low[2], low[1])
        caller = await ctx.caller()  # before any work for the placeholder
        if caller is None:
            return None
        row = await self._settled(row)
        if row is None:
            return None
        if row["state"] == "delivered":
            going = await self._going_on(call, ctx, row["song_id"], track_of(row))
            if going is not None:
                return going
            low = await self._below(ctx, row["song_id"])
            if low is None:
                return None
            return await self._below_minimum(call, ctx, caller, track_of(row), low[2])
        if (backing := await self._backing(row)) and await self._stands_in(caller, backing):
            return self._swap(call, "mediaId", {row["song_id"]: backing})
        who = (caller.username, call.client)
        if call.name == "getTranscodeStream" and direct_play(call, row["song_id"]):
            accepted = await self._accepted(call, ctx.head)
            if accepted is None:  # Navidrome could not tell: its error, never the silence
                return _http_error()
            if accepted is False:
                return None  # Navidrome's own answer: an invalid or stale decision (410)
            if accepted is not True:
                return accepted  # Navidrome's Subsonic error, as it gave it
            return self._serve(call, track_of(row), ctx.head, who, http_errors=True)
        if call.name == "getTranscodeDecision" and original_quality(call):
            answer = await self._decision(call)
            if answer is not None:
                return answer
        failure = await self.download_first.ensure(
            row["song_id"], caller.username, playing=self._playing(call, who, track_of(row))
        )
        return None if failure is None else subsonic_error(call, 0, f"audio unavailable: {failure}")

    async def _below_minimum(
        self,
        call: RestCall,
        ctx: RequestContext,
        caller: Caller,
        track: Track,
        minimum: Minimum,
        song: LibrarySong | None = None,
    ) -> HandlerResult:
        """The transcoding extension for a song whose file is below the listener's minimum
        (credentials checked). Navidrome decides from the file and signs its decision, as
        always; its direct play is noted for the client (by its name: per device) with
        the formats it plays as it is (``DirectPlay``) when the decision was at original
        quality (``original_quality``) - Navidrome's token tells neither, and is the same
        for another decision of the song in the same second: the latest decides a new
        play, while a play under way keeps the decisions it went on with (``_goes_on``). A
        transcode stream with such a decision - Navidrome accepting it first
        (``_accepted``) - plays from the add-ons as a ``stream`` does (``_from_addons``),
        with audio the client plays as it is; otherwise, and for any other decision (a
        bitrate limit, a conversion), Navidrome serves the file. ``song``: an owned song,
        whose play may upgrade a person's import."""
        key = (caller.username, call.client, call.get("transcodeParams") or "")
        if call.name == "getTranscodeDecision":
            answer = await library_answer(self.upstream, call)
            if answer is None:
                return None  # (unreachable: the proxy's own answer)
            token = _decision_token(answer.body) if answer.status == 200 else ""
            key = (caller.username, call.client, token)
            direct = DirectPlay.of(call) if token and original_quality(call) else None
            self._direct.pop(key, None)  # newest last
            if direct is not None:
                self._direct[key] = direct
                while len(self._direct) > MAX_DECISIONS:
                    self._direct.pop(next(iter(self._direct)))

            async def reply(receive: Receive, send: Send) -> None:
                await send_bytes(send, answer.status, answer.body, answer.headers)

            return reply
        direct = self._direct.get(key)
        if direct is None or not direct_play(call, str(call.get("mediaId"))):
            return None  # Navidrome's file, converted or as it is
        accepted = await self._accepted(call, ctx.head)
        if accepted is not True:
            # Refused, or not told: Navidrome answers for its own file (a Subsonic error
            # it gave: as it gave it).
            return None if accepted is None or accepted is False else accepted
        token = str(call.get("transcodeParams") or "")
        return await self._from_addons(
            call, ctx, caller, track, minimum, plays=direct.plays, upgrade=song,
            decision=(token, direct),
        )  # fmt: skip

    async def _decision(self, call: RestCall) -> Reply | None:
        """Navidrome's transcode decision for the placeholder itself, when it is direct play
        (the client plays the file as it is, whatever it turns out to be); None otherwise
        (download-first, then Navidrome decides from the real file)."""
        answer = await library_answer(self.upstream, call)
        if answer is None or answer.status != 200 or not _direct_play_decision(answer.body):
            return None

        async def reply(receive: Receive, send: Send) -> None:
            await send_bytes(send, 200, answer.body, answer.headers)

        return reply

    async def _accepted(self, call: RestCall, head: bool = False) -> bool | Reply | None:
        """Whether Navidrome accepts a transcode stream's decision (its signature, song,
        file and age: it serves the placeholder's first byte for it), before the add-ons'
        audio is served for it: asked with all the request's parameters (a form's too, in
        the order Navidrome reads them). False: Navidrome answers the request itself (it
        refused it: 4xx); a reply: the Subsonic error Navidrome answered with (a request
        without ``c`` or ``v``: error 10), passed on as it came - never asked again, which
        could serve the silent file; None: it could not tell."""
        drop = _CONDITIONAL | {b"content-type"}
        headers = [(k, v) for k, v in request_headers(call.headers) if k.lower() not in drop]
        query = urlencode(call.params).encode()
        try:
            check = await self.upstream.send(
                "GET", call.raw_path, query, [*headers, (b"range", b"bytes=0-0")], None
            )
        except Exception as exc:
            log.info("transcode stream not checked: %s", type(exc).__name__)
            return None
        try:
            if check.status_code == 206:  # the placeholder's first byte, for this decision
                return True
            if 400 <= check.status_code < 500:
                return False
            kind = check.headers.get("content-type", "").lower()
            if check.status_code != 200 or kind.startswith(_NOT_AN_ERROR):
                return None
            body = await _first_bytes(check)
            if len(body) >= _ERROR_BYTES or not _subsonic_error(body):
                return None
            drop = {b"content-length", b"content-encoding", b"content-range", b"accept-ranges"}
            headers = [(k, v) for k, v in response_headers(check) if k.lower() not in drop]

            async def reply(receive: Receive, send: Send) -> None:
                await send_bytes(send, 200, body, headers, head=head)

            return reply
        except Exception as exc:  # its answer broke off: it could not tell
            log.info("transcode stream not checked: %s", type(exc).__name__)
            return None
        finally:
            await check.aclose()

    async def jukebox(self, call: RestCall, ctx: RequestContext) -> HandlerResult:
        """jukeboxControl. While Navidrome's jukebox is off (its default), Shijhon gives
        Navidrome's own "not implemented" answer itself, after the (cached) credential
        check: a documented exception to forwarding, because Navidrome logs each such
        request with its full URL, credentials included, and clients poll it. Every request
        whose credentials Navidrome accepts is answered here then - whatever its HTTP
        method, also a browser's across origins (with the CORS headers Navidrome adds) -
        and while Navidrome cannot say whether it is on, a request gets an error, never a
        forward. With the jukebox on, placeholders are fetched first (download-first) - all
        of them before Navidrome gets the request, so none waits for the user's download
        turns or the hour's allowance (it is taken all the same: downloads after them wait
        longer). At the add-ons' limits only the first song of a queue that is set is the
        song being played; the others - and songs added to a queue - are queued downloads,
        after every listener's play."""
        placing = call.get("action") in ("set", "add")
        if not placing and self._jukebox_fresh() is True:
            return None  # the jukebox is on: Navidrome answers (no work here)
        caller = await ctx.caller()
        if caller is None:
            # Navidrome's own credential error: the check's answer; a request without
            # any credentials is forwarded (nothing in it for a log).
            return None
        enabled = await self.jukebox_state()
        if enabled is None:
            return _unavailable(ctx.head)
        if not enabled:
            return not_implemented(call)
        if not placing:
            return None
        pending, backed = [], {}
        for song_id in call.getall("id"):
            row = await self.placeholder(song_id, ctx)
            row = await self._settled(row) if row is not None else None
            if row is None or row["state"] == "delivered":
                continue
            if backing := await self._backing(row):
                backed[row["song_id"]] = backing
            else:
                pending.append(row["song_id"])
        if not pending:
            return self._swap(call, "id", backed) if backed else None
        # A queue that is set plays its first song. The upcoming ones are queued downloads
        # at the add-ons' limits, like an offline sync's - but the request is answered only
        # once they are all in place, so none waits for the user's own turns.
        current = call.getall("id")[0] if call.get("action") == "set" else None
        for song_id in pending:
            urgency = pacing.PLAY if song_id == current else pacing.QUEUED
            failure = await self.download_first.ensure(
                song_id, caller.username, playing=True, urgency=urgency
            )
            if failure is not None:
                return subsonic_error(call, 0, f"audio unavailable: {failure}")
        return self._swap(call, "id", backed) if backed else None

    # --- accounts that get real audio only ------------------------------------------------

    async def real_audio(
        self,
        call: RestCall,
        ctx: RequestContext,
        absent: Callable[[list[str]], Awaitable[set[str]]],
    ) -> HandlerResult:
        """An audio request - ``stream``, ``download``, ``getTranscodeDecision``,
        ``getTranscodeStream`` - of an account that gets real audio only
        (``[placeholders] real_audio_accounts``; its credentials checked): Navidrome's
        own file, never the add-ons. A song without its audio in the library - a silent
        placeholder (also one an owned recording plays for: that recording is the
        account's song), or one ``absent`` names (catalog songs, removed releases' songs)
        - goes to Navidrome as an ID it does not have, for its own answer to that ("not
        found"). Delivered audio has its use recorded first, so that no revert slips in
        before Navidrome serves it. A new placeholder still being written is waited for,
        as for everyone, and an archive of an album, artist or playlist with a silent file
        is refused. No delivery, preparation, fetch ahead or add-on request, ever."""
        try:
            return await self._real_audio(call, ctx, absent)
        except _BeingWritten:
            return _being_written(call)
        except Unsettled:
            return _being_written(call, "its file is being put right after a stop")

    async def _real_audio(
        self,
        call: RestCall,
        ctx: RequestContext,
        absent: Callable[[list[str]], Awaitable[set[str]]],
    ) -> HandlerResult:
        key = "mediaId" if call.name in ("getTranscodeDecision", "getTranscodeStream") else "id"
        if key == "mediaId" and call.get("mediaType") != "song":
            return None  # Navidrome's own answer (only songs)
        idents = list(dict.fromkeys(v for v in call.getall(key) if v))
        missing = set(await absent(idents))
        native: list[str] = []
        for ident in idents:
            if ident in missing:
                continue
            row = await self.placeholder(ident, ctx)
            if row is None:
                native.append(ident)  # an owned song, or an album, artist or playlist
            elif row["state"] != "delivered":
                missing.add(ident)
            else:
                row = await self.download_first.settled(ident, used=True)
                if row is None or row["state"] != "delivered":
                    missing.add(ident)  # reverted, or taken out, meanwhile
        if call.name == "download" and not missing and native:
            # Albums, artists and playlists are downloaded as archives: refused with a
            # silent file in them, as for everyone.
            song = None
            with contextlib.suppress(NavidromeError):
                song = await self.navidrome.song(native[0])
            if song is None:
                return self._archive(call, native[0])
            if self.engine.writing() and await self.placeholder(native[0], ctx) is not None:
                missing.add(native[0])  # a new placeholder, its row recorded meanwhile
        if missing:
            return Forward(
                call.rewritten(lambda k, v: ABSENT if k == key and v in missing else None)
            )
        return None

    def _jukebox_fresh(self) -> bool | None:
        """The jukebox's state while what was last learned still holds; None otherwise."""
        known = self._jukebox
        return known[1] if known is not None and known[0] >= time.monotonic() else None

    async def jukebox_enabled(self) -> bool:
        """Whether Navidrome's jukebox is known to be on (``jukebox_state``): not known is
        not on - nothing is placed or committed for it."""
        return await self.jukebox_state() is True

    async def jukebox_state(self) -> bool | None:
        """Whether Navidrome's jukebox is enabled (remembered for a minute): from its
        configuration as admins see it, else from the service account's jukebox role (an
        admin's is exactly that setting). Asking jukeboxControl itself would put the service
        account's credentials into Navidrome's log. While Navidrome cannot be asked, an
        "off" it said last stands (asked again after a few seconds: answering for it puts
        nothing in a log); None when it never said, or said "on" and that has expired: a
        request is not forwarded on a guess."""
        fresh = self._jukebox_fresh()
        if fresh is not None:
            return fresh
        now = time.monotonic()
        enabled: bool | None = None
        config = await self.navidrome.config()
        settings = config.get("config") if isinstance(config, dict) else None
        jukebox = settings.get("Jukebox") if isinstance(settings, dict) else None
        if isinstance(jukebox, dict) and isinstance(jukebox.get("Enabled"), bool):
            enabled = jukebox["Enabled"]
        else:
            try:
                user = await self.navidrome.subsonic("getUser", [("username", self.navidrome.user)])
                role = (user.get("user") or {}).get("jukeboxRole")
                enabled = role if isinstance(role, bool) else None
            except NavidromeError:
                enabled = None
        if enabled is not None:
            self._jukebox = (now + 60, enabled)
        elif self._jukebox is not None and not self._jukebox[1]:
            self._jukebox = (now + 5, False)
        else:
            return None
        return self._jukebox[1]

    # --- share links ------------------------------------------------------------------

    async def share(
        self, scope: Scope, receive: Receive, send: Send, *, deliver: bool = True
    ) -> bool:
        """``/share/s/<token>`` and ``/share/d/<id>``. Returns True if it answered.
        ``deliver`` False (a share of an account that gets real audio only): a silent
        placeholder in it is refused, never fetched."""
        path: str = scope["path"]
        if scope["method"] not in ("GET", "HEAD"):
            return False
        kind, _, ident = path.removeprefix("/share/").partition("/")
        if kind not in ("s", "d") or not ident:
            return False
        # (A shared collection's archive is looked at also with no placeholder yet: the
        # first may be written while Navidrome lists it.)
        if kind == "s" and not await self._may_hold_placeholders(delivered=True):
            return False
        answered = music_send(scope["method"], list(scope["headers"]), send)
        try:
            return await self._share(scope, receive, answered, kind, ident, deliver)
        except (_BeingWritten, Unsettled):
            await send_bytes(
                answered,
                503,
                b"Audio unavailable\n",
                [(b"content-type", b"text/plain")],
                head=scope["method"] == "HEAD",
            )
            return True

    async def _share(
        self, scope: Scope, receive: Receive, send: Send, kind: str, ident: str, deliver: bool
    ) -> bool:
        valid = False
        shared: list[str] = []
        if kind == "s":
            song = _jwt_claims(ident).get("id")
            if not isinstance(song, str):
                return False
            if self.engine.writing():
                # Looking a song up among the placeholders being written is work:
                # the link - the credential - is checked first.
                if not await self._valid_share(scope):
                    return False
                valid = True
            if not await self.placeholder(song):
                return False
            shared = [song]
        # The link is the credential: Navidrome validates it before any work is done.
        if not valid and not await self._valid_share(scope):
            return False
        songs = shared if kind == "s" else await self._shared_songs(ident)
        for song_id in await self.silent_among(songs, state="delivered"):
            await self.download_first.settled(song_id, used=True)  # played through the link
        silent = await self.silent_among(songs)
        if silent and not deliver:
            raise _BeingWritten(ident)
        if len(silent) > MAX_SHARE_TRACKS or any(s in self._share_preparing for s in silent):
            self._prepare_share(silent, f"share {ident[:16]}")
            await send_bytes(
                send,
                503,
                b"Audio unavailable\n",
                [(b"content-type", b"text/plain"), (b"retry-after", b"5")],
                head=scope["method"] == "HEAD",
            )
            return True
        for song_id in silent:
            await self.download_first.used(song_id)  # played through the link
            # The link is the credential: its downloads count as the share's own.
            failure = await self.download_first.ensure(song_id, f"share {ident[:16]}")
            if failure is not None:
                await send_bytes(
                    send,
                    503,
                    b"Audio unavailable\n",
                    [(b"content-type", b"text/plain")],
                    head=scope["method"] == "HEAD",
                )
                return True
        if kind == "s":
            return False
        # The share's archive: forwarded with no new placeholders moving into the library
        # from this check until Navidrome's answer starts, and after the writes under
        # way - a song that became a silent placeholder meanwhile is not served.
        async with self.engine.listing(wait=WRITE_WAIT_SECONDS) as ended:
            if not ended:
                raise _BeingWritten(ident)
            try:  # An incomplete listing cannot establish that the archive holds no silence.
                shared_now = await self._shared_songs(ident, strict=True)
            except NavidromeError:
                raise _BeingWritten(ident) from None
            now = await self.silent_among(shared_now)
            if now:
                raise _BeingWritten(ident)
            if await self._unfinished_among([{"id": song} for song in shared_now]):
                raise _BeingWritten(ident)
            path: bytes = scope.get("raw_path") or scope["path"].encode()
            headers = request_headers(list(scope["headers"]), keep_length=True)
            response = await self._ask(
                scope["method"], path, scope.get("query_string", b""), headers, None
            )
        if response is None:
            await _unreachable()(receive, send)
        else:
            await relay(response, receive, send, head=scope["method"] == "HEAD")
        return True

    def _prepare_share(self, songs: list[str], user: str) -> None:
        """Prepare a large share outside its request, deduplicated across share links.

        At most twenty workers per share; bulk admission bounds transfers across all
        shares and users. The validated archive listing already bounds the pending IDs.
        """
        if self.deliverer.spawn is None:
            return
        pending = [song for song in dict.fromkeys(songs) if song not in self._share_preparing]
        if not pending:
            return
        self._share_preparing.update(pending)

        async def prepare() -> None:
            todo = iter(pending)

            async def worker() -> None:
                for song in todo:
                    try:
                        await self.download_first.used(song)
                        await self.download_first.ensure(song, user, bulk=True, background=True)
                    finally:
                        self._share_preparing.discard(song)

            try:
                async with anyio.create_task_group() as group:
                    for _ in range(min(MAX_SHARE_TRACKS, len(pending))):
                        group.start_soon(worker)
            finally:
                self._share_preparing.difference_update(pending)

        self.deliverer.background(prepare)

    async def _valid_share(self, scope: Scope) -> bool:
        headers = [
            (k, v)
            for k, v in request_headers(list(scope["headers"]))
            if k.lower() not in _CONDITIONAL
        ]
        path: bytes = scope.get("raw_path") or scope["path"].encode()
        try:
            check = await self.upstream.send(
                "HEAD", path, scope.get("query_string", b""), headers, None
            )
        except Exception:
            # No verdict is not an invalid link: forwarding a subsequent GET could
            # succeed with an archive whose silent files were never checked.
            raise _BeingWritten("share") from None
        await check.aclose()
        if check.status_code >= 500:
            raise _BeingWritten("share")
        return check.status_code == 200

    @staticmethod
    def shared_song(token: str) -> str | None:
        """The song a share link's stream token (``/share/s/<token>``) names (unverified:
        Navidrome verifies the link itself)."""
        song = _jwt_claims(token).get("id")
        return song if isinstance(song, str) else None

    async def shared_songs(self, share_id: str) -> list[str]:
        """The songs of a share, completely listed (``NavidromeError`` otherwise)."""
        return await self._shared_songs(share_id, strict=True)

    async def _shared_songs(self, share_id: str, *, strict: bool = False) -> list[str]:
        """Completely list each resource; strict failures refuse the archive."""
        try:
            share = await self.navidrome.share(share_id)
            resources = share.get("resourceIds") if share else None
            if not isinstance(resources, str) or not resources:
                raise NavidromeError("share: unavailable resources")
            # Bound the number of resources; each collection is read in bounded pages.
            ids = resources.split(",", 5000)
            if len(ids) > 5000 or any(not ident for ident in ids):
                raise NavidromeError("share: inspection limit exceeded")
            kind = share.get("resourceType") if share else None
            if kind == "media_file":
                return ids
            if kind not in ("album", "playlist"):
                raise NavidromeError("share: unsupported resource")
            if len(ids) > MAX_SHARE_COLLECTIONS:
                raise NavidromeError("share: collection inspection limit exceeded")
            songs: list[str] = []
            for resource in ids:
                songs += await self.navidrome.archive_song_ids(kind, resource)
            return songs
        except NavidromeError:
            if strict:
                raise
            return []


_NOT_AN_ERROR = ("audio/", "video/", "application/octet-stream")  # content types
_ERROR_BYTES = 65536  # a Subsonic error answer is far smaller


async def _first_bytes(response: httpx.Response, limit: int = _ERROR_BYTES) -> bytes:
    """The start of an answer's body, decoded (at most ``limit`` bytes)."""
    data = b""
    async for chunk in response.aiter_bytes():
        data += chunk
        if len(data) >= limit:
            break
    return data[:limit]


def _span(status: int, headers: list[tuple[bytes, bytes]]) -> tuple[int, int | None] | None:
    """The first and last byte of the file an answer sends (its Content-Range, else a whole
    file's Content-Length); None when it does not tell."""
    told = {k.lower(): v.decode("latin-1") for k, v in headers}
    if status == 206:
        found = re.fullmatch(r"bytes (\d+)-(\d+)/\d+", told.get(b"content-range", "").strip())
        return (int(found.group(1)), int(found.group(2))) if found else None
    length = told.get(b"content-length", "")
    if not length:
        return (0, None)  # (a whole file of a size not told: its end is the answer's)
    return (0, int(length) - 1) if length.isdigit() and int(length) > 0 else None


def _subsonic_error(body: bytes) -> bool:
    """Whether an answer's body is a Subsonic error (JSON, JSONP or XML)."""
    return re.search(rb'"status"\s*:\s*"failed"|\bstatus="failed"', body) is not None


def _guarded(handler: Callable[[RestCall, RequestContext], Awaitable[HandlerResult]]) -> Any:
    """A handler whose new placeholder did not get its row in time answers with an
    error, never with Navidrome's silence."""

    async def guarded(call: RestCall, ctx: RequestContext) -> HandlerResult:
        try:
            return await handler(call, ctx)
        except _BeingWritten:
            return _being_written(call)
        except Unsettled:
            return _being_written(call, "its file is being put right after a stop")

    return guarded


def _being_written(call: RestCall, why: str = "the song is being added to the library") -> Reply:
    """The answer while a new placeholder has no row yet (or a song's file is being put
    right): an error - as an HTTP error for ``getTranscodeStream``, which Navidrome answers
    so."""
    if call.name == "getTranscodeStream":

        async def reply(receive: Receive, send: Send) -> None:
            await send_bytes(send, 503, b"Service Unavailable\n", _HTTP_ERROR)

        return reply
    return subsonic_error(call, 0, f"audio unavailable: {why}; try again")


def _unreachable() -> Reply:
    """As the proxy answers when Navidrome cannot be reached."""

    async def reply(receive: Receive, send: Send) -> None:
        await send_bytes(
            send, 502, b"Navidrome is unreachable\n", [(b"content-type", b"text/plain")]
        )

    return reply


def _unavailable(head: bool) -> Reply:
    """A request Shijhon neither answers for Navidrome nor forwards: Navidrome could not be
    asked what it needs to know."""

    async def reply(receive: Receive, send: Send) -> None:
        headers = [(b"content-type", b"text/plain"), (b"retry-after", b"5")]
        await send_bytes(send, 503, b"Navidrome is not answering yet\n", headers, head=head)

    return reply


def _http_error() -> Reply:
    async def reply(receive: Receive, send: Send) -> None:
        await send_bytes(send, 500, b"Internal Server Error\n", _HTTP_ERROR)

    return reply


def original_quality(call: RestCall) -> bool:
    """A transcode decision (its JSON client profile) that sets no bitrate limit and no
    required codec limitation: the client asks for the file as it is, if it can play
    it. Anything unreadable: not."""
    try:
        info = json.loads(call.body or b"")
    except ValueError:
        return False
    if not isinstance(info, dict):
        return False
    limit = info.get("maxAudioBitrate")
    if limit not in (None, 0) and not (isinstance(limit, (int, float)) and limit <= 0):
        return False
    profiles = info.get("codecProfiles") or []
    if not isinstance(profiles, list):
        return False  # Navidrome's own answer (an invalid profile)
    for profile in profiles:
        limitations = profile.get("limitations") if isinstance(profile, dict) else None
        if not isinstance(limitations, list) and limitations is not None:
            return False
        for limitation in limitations or []:
            if not isinstance(limitation, dict) or limitation.get("required"):
                return False
    return True


# Navidrome 0.65.0's names of one container (``core/stream/aliases.go``), as far as the
# add-ons' audio needs them; and of one codec.
_CONTAINERS = (
    frozenset({"aac", "adts", "m4a", "mp4", "m4b", "m4p"}),
    frozenset({"mpeg", "mp3", "mp2"}),
    frozenset({"ogg", "oga", "opus"}),
)
_CODECS = (frozenset({"aac", "adts"}),)
# The add-ons' audio by its format (``Opened.kind``): its container, as Navidrome names a
# file of it, and its codecs - an M4A's is not read: AAC or ALAC.
_AUDIO = {
    "flac": ("flac", ("flac",)),
    "mp3": ("mp3", ("mp3",)),
    "m4a": ("m4a", ("aac", "alac")),
    "opus": ("opus", ("opus",)),
    "ogg": ("ogg", ("vorbis",)),
}


def _named(value: str, names: tuple[str, ...], groups: tuple[frozenset[str], ...]) -> bool:
    return value in names or any(value in g and not g.isdisjoint(names) for g in groups)


@dataclass(frozen=True)
class DirectPlay:
    """What a client plays as it is, by the direct-play profiles of its transcode decision
    (the OpenSubsonic transcoding extension), read as Navidrome 0.65.0 reads them for a
    file: a profile whose protocols name HTTP (or none), whose containers name the audio's
    (or none) and whose codecs name its codec (or none; an M4A, whose codec is not read,
    needs AAC and ALAC both), for two channels. Codec limitations do not matter: a
    decision at original quality has none that is required."""

    # Each profile: its protocols, containers and codecs (lower case), its channels (0: any).
    profiles: tuple[tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], int], ...]

    @classmethod
    def of(cls, call: RestCall) -> DirectPlay | None:
        """The client profile of a ``getTranscodeDecision`` (its JSON body); None when it
        cannot be read."""
        try:
            info = json.loads(call.body or b"")
        except ValueError:
            return None
        profiles = info.get("directPlayProfiles") if isinstance(info, dict) else None
        if not isinstance(profiles, list):
            return None
        read: list[tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], int]] = []
        for profile in profiles:
            if not isinstance(profile, dict):
                continue
            fields: list[tuple[str, ...]] = []
            for key in ("protocols", "containers", "audioCodecs"):
                value = profile.get(key) or []
                if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                    break
                fields.append(tuple(v.lower() for v in value))
            channels = profile.get("maxAudioChannels") or 0
            if len(fields) == 3 and isinstance(channels, int):
                read.append((fields[0], fields[1], fields[2], channels))
        return cls(tuple(read))

    def plays(self, kind: str | None) -> bool:
        """Whether the client plays the add-ons' audio of this format as it is (not
        told: no)."""
        audio = _AUDIO.get(kind or "")
        if audio is None:
            return False
        container, codecs = audio
        for protocols, containers, names, channels in self.profiles:
            if protocols and "http" not in protocols:
                continue
            if containers and not _named(container, containers, _CONTAINERS):
                continue
            if names and not all(_named(codec, names, _CODECS) for codec in codecs):
                continue
            if 0 < channels < 2:
                continue
            return True
        return False


def _decision_token(body: bytes) -> str:
    """The token of Navidrome's getTranscodeDecision answer (JSON or XML) when it is direct
    play; "" otherwise."""
    if not _direct_play_decision(body):
        return ""
    try:
        data = json.loads(body)
    except ValueError:
        tag = re.search(rb"<transcodeDecision\b[^>]*>", body)
        found = re.search(rb'\btranscodeParams="([^"]+)"', tag.group(0)) if tag else None
        return found.group(1).decode("ascii", "replace") if found else ""
    answer = data.get("subsonic-response") if isinstance(data, dict) else None
    decision = answer.get("transcodeDecision") if isinstance(answer, dict) else None
    token = decision.get("transcodeParams") if isinstance(decision, dict) else None
    return token if isinstance(token, str) else ""


def _direct_play_decision(body: bytes) -> bool:
    """Whether Navidrome's getTranscodeDecision answer (JSON or XML) is direct play."""
    try:
        data = json.loads(body)
    except ValueError:
        return re.search(rb"<transcodeDecision\b[^>]*\bcanDirectPlay=\"true\"", body) is not None
    answer = data.get("subsonic-response") if isinstance(data, dict) else None
    decision = answer.get("transcodeDecision") if isinstance(answer, dict) else None
    return isinstance(decision, dict) and decision.get("canDirectPlay") is True


def direct_play(call: RestCall, song_id: str) -> bool:
    """Whether a ``getTranscodeStream`` request's decision (its ``transcodeParams`` token,
    read unverified - the caller's credentials are checked, and the song is one they may
    stream anyway) plays the file as it is: direct play, or no target format, for this
    song, not expired."""
    claims = _jwt_claims(call.get("transcodeParams") or "")
    if claims.get("mid") != song_id:
        return False
    expires = claims.get("exp")
    if isinstance(expires, (int, float)) and expires < time.time():
        return False  # Navidrome's own answer: gone
    return claims.get("dp") is True or not claims.get("f")


def _jwt_claims(token: str) -> dict[str, Any]:
    """The payload of a JWT, unverified (Navidrome verifies the link itself)."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError):
        return {}
    return claims if isinstance(claims, dict) else {}

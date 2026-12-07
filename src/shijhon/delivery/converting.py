"""Streamed conversions: a placeholder's stream converted while the add-on's answer arrives.

A ``stream`` request that Navidrome would answer by converting the song's audio
(``intercept.converted``) used to wait until the whole file was downloaded, put in place
and converted by Navidrome (download-first). For the common case it is converted here
instead, as the add-on's answer arrives, and sent as ffmpeg produces it:

- a ``stream`` (GET or POST) from the start - a ``Range`` gets the whole stream from the
  start, as Navidrome answers a fresh conversion - with no ``timeOffset``;
- into one of Navidrome's built-in lossy formats (MP3, Opus, AAC), with Navidrome's
  built-in command for it and no player of the user's app with a transcoding or a bitrate
  limit of its own on the server (Navidrome's ``transcoding`` and ``player`` tables, read
  through its native API and remembered for a minute);
- from audio that ffmpeg can read as it arrives, told from its first bytes
  (``delivery/conversion_source.py``): FLAC, MP3, an M4A (AAC or ALAC) whose index comes
  before its audio, PCM WAV, and a lossless Ogg FLAC or fragmented ALAC MP4. ffmpeg reads an
  M4A whose index follows its audio to the end and silently writes nothing, so such a file
  goes download-first; so does a request whose decision needs a bitrate those bytes do not
  tell exactly (a lossy Ogg or fragmented MP4 source's own: only the whole file tells it);
- when Navidrome's own decision on those bytes converts (a request it would serve as it is
  after all - TagLib's bitrate within the limit - is a plain stream);
- while fewer than the limit of conversions run (``[delivery] stream_conversions``);
  past it a request goes download-first rather than waiting.

Everything else stays download-first, as before: downloads, shares, the jukebox, the
transcoding extension, a conversion to FLAC, offsets, a probe (``HEAD``), customized
commands and player settings, other formats and other sources. A conversion is a request
for another representation: no earlier file of the song is chosen for it by its
conditions (``intercept._earlier_file``), and the listener's play of the song as it is goes
on with the original it was made of.

Parity with Navidrome 0.65.0 (``core/stream/decider.go``, ``core/ffmpeg/ffmpeg.go``,
``core/ffmpeg/mp3_xing.go``, ``core/stream/media_streamer.go``): the bitrate is the
requested one for lossless audio (else the format's default, from Navidrome's table), and
the source's own capped by the request for lossy audio, as TagLib reads it; the sample rate
and channels are the source's within the codec's limits; the arguments are Navidrome's
``buildDynamicArgs`` with the input a pipe, and an MP3's output gets the Info frame that
states its length, which ffmpeg cannot write to a pipe (``piped_head``). The answer is a
fresh conversion's: 200, ``Accept-Ranges: none``, no ``Content-Length``, no validator, the
request's conditions not looked at, ``X-Content-Duration`` the library file's length as
Navidrome keeps it (else the placeholder's). When ``estimateContentLength`` asks, the length
is Navidrome's estimate and the body is cut or padded with zeros to it, as Navidrome's
default (``DevMatchEstimatedContentLength``) sends it.

ffmpeg is fed the answer a plain stream of the song would have been sent - the song in its
final form, its tags the library's - read through the play's own link, held and read on as
a plain stream's (``delivery/retain.py``): with ``keep_streamed_audio`` the song goes into
the library once its answer has been read to its end, as a plain play's does, and the file
kept is the final form, never the converted output. A client that leaves stops ffmpeg (it
is killed and waited for), closes the add-on's answer and gives the conversion's place
back. Its place is taken when it is decided, and its run (``Run``) owns it with the
add-on's answer: both are given back on every way out, also when the reply is never
called. A conversion that fails before its first bytes are sent (ffmpeg not started, or no
audio in what it wrote) goes download-first in the same request; a source that breaks off
after them drops the connection, as Navidrome does, never a clean end.
"""

from __future__ import annotations

import contextlib
import logging
import math
import re
import shutil
import struct
import subprocess
import time
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import anyio
import anyio.abc
from anyio.abc import Process

from shijhon.delivery.conversion_source import Source, navidrome_seconds
from shijhon.navidrome.client import NavidromeError, NavidromeService
from shijhon.proxy.params import RestCall
from shijhon.proxy.upstream import Receive, Send

log = logging.getLogger(__name__)

# Navidrome 0.65.0's built-in lossy transcodings (``consts.DefaultTranscodings``): the
# ffmpeg codec, output format and content type (Navidrome's mime table) of each; its
# command as stored, to tell a customized one; its default bitrate.
CODECS = {"mp3": "libmp3lame", "opus": "libopus", "aac": "aac"}
OUTPUTS = {"mp3": "mp3", "opus": "opus", "aac": "adts"}
CONTENT_TYPES = {"mp3": "audio/mpeg", "opus": "audio/ogg", "aac": "audio/aac"}
DEFAULT_COMMANDS = {
    "mp3": "ffmpeg -ss %t -i %s -map 0:a:0 -map_metadata 0 -map_metadata 0:s:a:0 -b:a %bk"
    " -v 0 -f mp3 -",
    "opus": "ffmpeg -ss %t -i %s -map 0:a:0 -map_metadata 0 -map_metadata 0:s:a:0 -b:a %bk"
    " -v 0 -c:a libopus -f opus -",
    "aac": "ffmpeg -ss %t -i %s -map 0:a:0 -map_metadata 0 -map_metadata 0:s:a:0 -b:a %bk"
    " -v 0 -c:a aac -f adts -",
}
DEFAULT_BITRATES = {"mp3": 192, "opus": 128, "aac": 256}
FALLBACK_BITRATE = 256  # Navidrome's, for a format with no default
# The codecs' own limits (``core/stream/codec.go``).
FIXED_RATES = {"opus": 48000}
# The only sample rates the MP3 and AAC encoders take, in ascending order.
RATES = {
    "mp3": (8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000),
    "aac": (7350, 8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000, 64000,
            88200, 96000),
}  # fmt: skip
MAX_CHANNELS = {"mp3": 2, "opus": 8}

SETTINGS_SECONDS = 60.0  # Navidrome's transcodings and players are remembered this long
SETTINGS_WAIT = 3.0  # ... and waited for at most this long (else download-first)
SETTINGS_RETRY = 5.0  # a failed read is not tried again before this long
FIRST_BYTES = 4096  # output held back until this much came (or ffmpeg ended)
STOP_SECONDS = 5.0  # a killed ffmpeg's exit is waited for at most this long

_INTEGER = re.compile(r"[+-]?\d+")
_TRUE = {"1", "t", "T", "TRUE", "true", "True"}


@dataclass(frozen=True)
class Wanted:
    """What a request asks of a conversion, as Navidrome resolves it before it looks at
    the audio: the output format, the requested bitrate (0: none), the format's default
    bitrate (Navidrome's table) and whether the length is to be estimated."""

    format: str
    bitrate: int
    default_bitrate: int
    estimate: bool


@dataclass(frozen=True)
class Plan:
    """A streamed conversion decided: the arguments ffmpeg runs with, the output's format
    and bitrate (kbit/s, 0: the encoder's own), and the source it was decided from."""

    arguments: list[str]
    format: str
    bitrate: int
    source: Source


def time_offset(call: RestCall) -> int:
    """The request's ``timeOffset`` as Navidrome reads it (an integer, else 0)."""
    value = call.get("timeOffset") or ""
    return int(value) if _INTEGER.fullmatch(value) else 0


def estimated(call: RestCall) -> bool:
    return (call.get("estimateContentLength") or "") in _TRUE


# --- Navidrome's decision and command ------------------------------------------------


def converts(requested: str, bitrate: int, source: Source, downsampling: str | None) -> bool | None:
    """Whether Navidrome 0.65.0 would convert this source for a request of ``requested``
    (format, "" none) and ``bitrate`` (``ResolveRequest``, legacy client): a format of
    its own is direct play unless the source's bitrate is above the request's; a bitrate
    alone converts (to ``downsampling``) only below the source's. None: the source's
    bitrate is not known well enough to tell (Navidrome decides)."""
    if requested:
        if requested == source.container:
            return source.above(bitrate) if bitrate else False
        return True
    if not bitrate or not downsampling:
        return False
    return source.above(bitrate)


def plan(wanted: Wanted, source: Source, ffmpeg: str = "ffmpeg") -> Plan | None:
    """The conversion Navidrome would run for ``wanted`` on ``source``, with its input a
    pipe (``computeTranscodedStream``, ``buildDynamicArgs``); None: its bitrate (a lossy
    source's own) is not known well enough."""
    fmt = wanted.format
    bitrate: int
    if source.lossless:  # the request's, else the format's default
        bitrate = wanted.bitrate or wanted.default_bitrate
    elif source.kbps is not None:  # the source's own
        bitrate = source.kbps
    else:
        return None
    if wanted.bitrate and bitrate > 0 and bitrate > wanted.bitrate:
        bitrate = wanted.bitrate
    rate = FIXED_RATES.get(fmt, source.rate)
    if (rates := RATES.get(fmt)) and rate > 0:  # the next one taken, else the highest
        rate = next((r for r in rates if r >= rate), rates[-1])
    channels = source.channels
    if (most := MAX_CHANNELS.get(fmt)) is not None and channels > most:
        channels = most
    args = [ffmpeg, "-i", "pipe:0", "-map", "0:a:0", "-map_metadata", "0"]
    args += ["-map_metadata", "0:s:a:0", "-c:a", CODECS[fmt]]
    if bitrate > 0:
        args += ["-b:a", f"{bitrate}k"]
    if rate > 0:
        args += ["-ar", str(rate)]
    if channels > 0:
        args += ["-ac", str(channels)]
    args += ["-v", "0", "-f", OUTPUTS[fmt], "-"]
    return Plan(args, fmt, bitrate, source)


def _float32(value: float) -> float:
    return float(struct.unpack("f", struct.pack("f", value))[0])


def go_float32(value: float) -> str:
    """``value`` as Navidrome writes a float32 (``strconv.FormatFloat(v, 'G', -1, 32)``): its
    shortest decimal, in positional form for any length of a song."""
    single = _float32(value)
    for digits in range(9):
        text = f"{single:.{digits}e}"
        if _float32(float(text)) == single:
            break
    plain = format(Decimal(text), "f")
    return plain.rstrip("0").rstrip(".") if "." in plain else plain


def duration_of(duration_ms: int) -> float:
    """A placeholder's length as Navidrome reads it (TagLib's milliseconds of its silent
    FLAC, ``placeholders/silence.py``), the ``X-Content-Duration`` of its fresh conversion."""
    from shijhon.placeholders.silence import SAMPLE_RATE, samples_for

    milliseconds = int(samples_for(duration_ms) * 1000.0 / SAMPLE_RATE + 0.5)
    return navidrome_seconds(milliseconds)


def content_length(duration: float, bitrate: int) -> int | None:
    """Navidrome's estimated length of a conversion from the start
    (``EstimatedContentLength``: the float32 length in float64 arithmetic); None when it
    is 0, which Navidrome does not send."""
    return int(_float32(duration) * bitrate * 1000 / 8) or None


# --- the MP3 Info frame (Navidrome's ``core/ffmpeg/mp3_xing.go``) --------------------

_MP3_BITRATES = (
    (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0),  # MPEG 1
    (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0),  # MPEG 2 and 2.5
)
_MP3_RATES = (
    (11025, 12000, 8000, 0),  # MPEG 2.5
    (0, 0, 0, 0),  # reserved
    (22050, 24000, 16000, 0),  # MPEG 2
    (44100, 48000, 32000, 0),  # MPEG 1
)
_ID3_HEADER = 10
_INFO_TAG = 12  # "Info", its flags and the frame count
_MAX_TAG = 64 << 10  # past it the stream is left as it is


@dataclass(frozen=True)
class _Frame:
    rate: int
    samples: int  # per frame
    size: int  # bytes, the header's too
    tag_at: int  # where a Xing tag sits in it (after a CRC, when one follows the header)


def _mp3_frame(header: bytes) -> _Frame | None:
    """An MPEG Layer III frame's header read, or None."""
    version, layer = (header[1] >> 3) & 0x03, (header[1] >> 1) & 0x03
    if header[0] != 0xFF or header[1] & 0xE0 != 0xE0 or version == 1 or layer != 1:
        return None
    mpeg1 = version == 3
    rate = _MP3_RATES[version][(header[2] >> 2) & 0x03]
    bitrate = 1000 * _MP3_BITRATES[0 if mpeg1 else 1][header[2] >> 4]
    if not rate or not bitrate:
        return None
    samples = 1152 if mpeg1 else 576
    mono = (header[3] >> 6) & 0x03 == 3
    side = (17 if mono else 32) if mpeg1 else (9 if mono else 17)
    size = samples // 8 * bitrate // rate + ((header[2] >> 1) & 0x01)
    tag_at = 4 + side + (2 if header[1] & 0x01 == 0 else 0)
    return _Frame(rate, samples, size, tag_at)


def _info_frame(first: bytes, duration: float) -> bytes | None:
    """A silent Info frame stating how many frames follow it: the first frame's header
    without its CRC, its bitrate raised until the tag fits."""
    header = bytearray(first[:4])
    header[1] |= 0x01
    frame = _mp3_frame(bytes(header))
    while frame is not None and frame.size < frame.tag_at + _INFO_TAG:
        header[2] = (header[2] + 0x10) & 0xFF  # the next bitrate (15 is none: the end)
        frame = _mp3_frame(bytes(header))
    if frame is None:
        return None
    frames = math.floor(_float32(duration) * frame.rate / frame.samples + 0.5)
    if not 1 <= frames <= 0xFFFFFFFF:
        return None
    out = bytearray(frame.size)
    out[:4] = header
    out[frame.tag_at : frame.tag_at + _INFO_TAG] = b"Info" + struct.pack(">II", 1, frames)
    return bytes(out)


def piped_head(data: bytes, duration: float) -> bytes | int:
    """The first bytes of a conversion as Navidrome sends them (``patchPipedHeader``): an
    MP3's with an Info frame before its first frame, which ffmpeg writes into a file but
    not into a pipe, so that players know its length; else as they are. An int: how many
    bytes it needs to tell (fewer at the end of the output: as they are)."""
    if _float32(duration) <= 0:
        return data
    if len(data) < _ID3_HEADER:
        return _ID3_HEADER
    start = 0
    if data[:3] == b"ID3":
        start = _ID3_HEADER + (
            (data[6] & 0x7F) << 21 | (data[7] & 0x7F) << 14 | (data[8] & 0x7F) << 7
            | (data[9] & 0x7F)
        ) + (_ID3_HEADER if data[5] & 0x10 else 0)  # fmt: skip
        if start > _MAX_TAG:
            return data
    if len(data) < start + 4:
        return start + 4
    frame = _mp3_frame(data[start : start + 4])
    if frame is None:
        return data
    if len(data) < start + frame.size:
        return start + frame.size
    if data[start + frame.tag_at : start + frame.tag_at + 4] in (b"Xing", b"Info"):
        return data
    info = _info_frame(data[start : start + 4], duration)
    if info is None:
        return data
    return data[:start] + info + data[start:]


def headers(fmt: str, duration: float, length: int | None) -> list[tuple[bytes, bytes]]:
    """A fresh conversion's headers, as Navidrome sends them."""
    out = [
        (b"x-content-type-options", b"nosniff"),
        (b"x-content-duration", go_float32(duration).encode()),
        (b"accept-ranges", b"none"),
        (b"content-type", CONTENT_TYPES[fmt].encode()),
    ]
    if length is not None:
        out.append((b"content-length", str(length).encode()))
    return out


# --- running conversions -------------------------------------------------------------


class Conversions:
    """The streamed conversions: what a request may have (``wanted``), how many run at
    once (``limit``: past it a request goes download-first; 0: none streamed), and each
    one's run (``reply``)."""

    def __init__(
        self,
        navidrome: NavidromeService | None,
        *,
        limit: int = 4,
        ffmpeg: str | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.navidrome = navidrome
        self.limit = limit
        self.ffmpeg = ffmpeg if ffmpeg is not None else shutil.which("ffmpeg")
        self.clock = clock
        self.running = 0  # conversions holding a place (also before their ffmpeg starts)
        self.processes: set[int] = set()  # ffmpeg processes running now (observable)
        self.started = 0  # conversions that began sending (observable)
        self._settings: tuple[float, dict[str, Any], list[dict[str, Any]]] | None = None
        self._refreshing: anyio.Event | None = None  # a refresh of them under way
        self._failed_until = 0.0  # a failed refresh, remembered until then

    @property
    def enabled(self) -> bool:
        return self.limit > 0 and self.ffmpeg is not None

    def reserve(self) -> Callable[[], None] | None:
        """A conversion's place, when one is free at once (never waited for): its release,
        which may be called more than once."""
        if not self.enabled or self.running >= self.limit:
            return None
        self.running += 1
        released = False

        def release() -> None:
            nonlocal released
            if not released:
                released = True
                self.running -= 1

        return release

    def could(
        self, call: RestCall, requested: tuple[str, int], downsampling: str | None
    ) -> str | None:
        """Why the request cannot be a conversion streamed as it arrives, by the request
        alone (no await, nothing read); None: it could. ``downsampling`` as for ``wanted``."""
        if not self.enabled:
            return "streamed conversions are off" if self.limit <= 0 else "no ffmpeg"
        if call.http_method not in ("GET", "POST"):
            return "a probe"
        if time_offset(call) > 0:
            return "an offset"
        fmt = requested[0] or (downsampling or "").lower()
        if not fmt:
            return "Navidrome's downsampling format is not known"
        if fmt not in CODECS:
            return f"{fmt} output"
        return None

    async def wanted(
        self, call: RestCall, user: str, requested: tuple[str, int], downsampling: str | None
    ) -> Wanted | str:
        """What the request asks of a conversion that could be streamed, or why it goes
        download-first. ``requested``: its format and bitrate (``requested_processing``);
        ``downsampling``: Navidrome's ``DefaultDownsamplingFormat`` (None: not known)."""
        if (why := self.could(call, requested, downsampling)) is not None:
            return why
        bitrate = requested[1]
        fmt = requested[0] or (downsampling or "").lower()
        settings = await self._navidrome_settings()
        if settings is None:
            return "Navidrome's transcoding settings could not be read"
        transcodings, players = settings
        row = transcodings.get(fmt)
        if row is not None and (row.get("command") or "") not in ("", DEFAULT_COMMANDS[fmt]):
            return f"Navidrome's {fmt} command is customized"
        for player in players:
            if player.get("userName") != user or player.get("client") != call.client:
                continue
            if player.get("transcodingId") or _number(player.get("maxBitRate")):
                return "the app's player has its own transcoding settings in Navidrome"
        default = _number(row.get("defaultBitRate")) if row is not None else 0
        default = default or DEFAULT_BITRATES.get(fmt, FALLBACK_BITRATE)
        return Wanted(fmt, bitrate, default, estimated(call))

    async def _navidrome_settings(
        self,
    ) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]] | None:
        """Navidrome's transcodings (by format) and players, remembered a minute. One
        refresh at a time, which every caller waits for within ``SETTINGS_WAIT`` all told
        (its wait for the refresh too); a failed one is remembered a moment, so the callers
        that waited for it do not try again one after the other."""
        now = self.clock()
        cached = self._settings
        if cached is not None and cached[0] > now:
            return cached[1], cached[2]
        if self.navidrome is None:
            return {}, []
        if self._failed_until > now:
            return None
        with anyio.move_on_after(SETTINGS_WAIT):
            if self._refreshing is None:
                self._refreshing = anyio.Event()
                done = self._refreshing
                try:
                    rows = await self.navidrome.transcodings()
                    players = await self.navidrome.players()
                except NavidromeError as exc:
                    log.info("Navidrome's transcoding settings not read: %s", exc)
                    self._failed_until = self.clock() + SETTINGS_RETRY
                else:
                    transcodings: dict[str, dict[str, Any]] = {}
                    for row in rows:
                        transcodings.setdefault(str(row.get("targetFormat") or ""), row)
                    self._settings = (self.clock() + SETTINGS_SECONDS, transcodings, players)
                finally:
                    self._refreshing = None
                    done.set()
            else:
                await self._refreshing.wait()
        cached = self._settings
        if cached is not None and cached[0] > self.clock():
            return cached[1], cached[2]
        if self._refreshing is None and self._failed_until <= self.clock():
            # (Its time ran out: a refresh still under way may finish for the next one.)
            log.info("Navidrome's transcoding settings not read within %ss", SETTINGS_WAIT)
        return None

    def run(
        self,
        plan: Plan,
        response: list[tuple[bytes, bytes]],
        source: Callable[[], tuple[AsyncIterator[bytes] | None, Callable[[], Awaitable[None]]]],
        close: Callable[[], Awaitable[None]],
        size: int | None,
        release: Callable[[], None],
        *,
        duration: float = 0.0,
        length: int | None = None,
        title: str = "",
        began: Callable[[], None] | None = None,
        fallback: Callable[[Receive, Send], Awaitable[None]] | None = None,
        background: Callable[[Callable[[], Awaitable[Any]]], None] | None = None,
    ) -> Run:
        """A conversion decided, its place taken (``release``): see :class:`Run`."""
        return Run(
            self, plan, response, source, close, size, release,
            duration=duration, length=length,
            title=title, began=began, fallback=fallback, background=background,
        )  # fmt: skip


class Run:
    """A streamed conversion decided: it owns its place among the conversions
    (``release``) and the add-on's answer it converts (``close`` closes it before ``source``
    took it over: ``source`` gives the body to read and its own close, once it goes to the
    client - held and read on). Called as the request's reply, it gives both back on every
    way out; one that is never called (the request ended otherwise) gives them back when
    it is let go of, or by ``discard``.

    Its headers go once ffmpeg produced its first bytes (``began`` then), with the MP3
    Info frame stating ``duration`` (``piped_head``), and its body is cut or padded with
    zeros to ``length`` (the estimate it states, if any); a launch that
    fails, or ffmpeg ending with no audio before that, is answered by ``fallback``
    (download-first), after the answer was closed and the place given back. A source that
    breaks off, before its stated size or by an error, ends the answer without a clean end
    (the connection dropped), as Navidrome does."""

    def __init__(
        self,
        conversions: Conversions,
        plan: Plan,
        response: list[tuple[bytes, bytes]],
        source: Callable[[], tuple[AsyncIterator[bytes] | None, Callable[[], Awaitable[None]]]],
        close: Callable[[], Awaitable[None]],
        size: int | None,
        release: Callable[[], None],
        *,
        duration: float,
        length: int | None,
        title: str,
        began: Callable[[], None] | None,
        fallback: Callable[[Receive, Send], Awaitable[None]] | None,
        background: Callable[[Callable[[], Awaitable[Any]]], None] | None,
    ) -> None:
        self.conversions, self.plan, self.response = conversions, plan, response
        self.source, self.size, self.title = source, size, title
        self.duration, self.length = duration, length
        self.began, self.fallback = began, fallback
        self._close, self._release = close, release
        self._state = {"taken": False}  # called, or discarded
        weakref.finalize(self, _abandoned, self._state, release, close, background)

    async def discard(self) -> None:
        """Never to be called: the answer closed and the place given back."""
        if not self._state["taken"]:
            self._state["taken"] = True
            self._release()
            with anyio.CancelScope(shield=True), contextlib.suppress(Exception):
                await self._close()

    async def __call__(self, receive: Receive, send: Send) -> None:
        if self._state["taken"]:  # (discarded: nothing left to convert)
            if self.fallback is not None:
                await self.fallback(receive, send)
            return
        self._state["taken"] = True
        conversions, plan, title, size = self.conversions, self.plan, self.title, self.size
        body: AsyncIterator[bytes] | None = None
        close = self._close
        process: Process | None = None
        fed = 0
        broken = False  # the source broke off before its end
        sent = False  # the headers went out
        failed = False  # nothing useful before them: download-first
        try:
            body, close = self.source()
            if body is None:
                failed = True
                raise _Over
            try:
                process = await anyio.open_process(
                    plan.arguments,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
            except OSError as exc:
                log.warning("%r: ffmpeg did not start: %s", title, type(exc).__name__)
                failed = True
                raise _Over from None
            conversions.processes.add(process.pid)
            stdin, stdout = process.stdin, process.stdout
            assert stdin is not None and stdout is not None
            feeding = body

            async def feed() -> None:
                nonlocal fed, broken
                whole = False
                try:
                    async for chunk in feeding:
                        if not chunk:
                            continue
                        try:
                            await stdin.send(chunk)
                        except (anyio.BrokenResourceError, anyio.ClosedResourceError, OSError):
                            return  # ffmpeg stopped reading (it ended or failed): its exit tells
                        fed += len(chunk)
                    whole = True
                except Exception as exc:  # the source broke off
                    broken = True
                    log.info("%r: its audio broke off: %s", title, type(exc).__name__)
                finally:
                    if whole and size is not None and fed < size:
                        broken = True  # (it ended short of its stated size)
                    with anyio.CancelScope(shield=True), contextlib.suppress(Exception):
                        await stdin.aclose()

            async def gone(scope: anyio.CancelScope) -> None:
                while (await receive())["type"] != "http.disconnect":
                    pass
                scope.cancel()

            async def answer(tg: anyio.abc.TaskGroup) -> None:
                nonlocal failed, sent
                first = bytearray()
                output = stdout.__aiter__()
                ended = False
                while True:
                    head = piped_head(bytes(first), self.duration)
                    needed = max(FIRST_BYTES, head if isinstance(head, int) else 0)
                    if ended or len(first) >= needed:
                        break
                    try:
                        first += await output.__anext__()
                    except StopAsyncIteration:
                        ended = True
                code: int | None = None
                if ended:
                    code = await process.wait()
                    if code != 0 or broken or not has_audio(plan.format, bytes(first)):
                        log.info(
                            "%r: the conversion produced no audio (%s bytes, exit %s)%s",
                            title, len(first), code,
                            "; download-first" if self.fallback is not None else "",
                        )  # fmt: skip
                        failed = True
                        tg.cancel_scope.cancel()
                        return
                conversions.started += 1
                if self.began is not None:
                    self.began()
                sent = True
                await send({"type": "http.response.start", "status": 200, "headers": self.response})
                limit, count = self.length or 0, 0

                async def body(chunk: bytes) -> bool:
                    """``chunk`` sent, within the length stated; whether that is complete."""
                    nonlocal count
                    if limit:
                        chunk = chunk[: limit - count]
                    if chunk:
                        await send({"type": "http.response.body", "body": chunk, "more_body": True})
                        count += len(chunk)
                    return bool(limit) and count >= limit

                complete = await body(bytes(first) if isinstance(head, int) else head)
                if not ended and not complete:
                    async for chunk in output:
                        if await body(chunk):
                            complete = True
                            break
                    if not complete:
                        code = await process.wait()
                if complete:
                    # (Navidrome cuts what goes past its estimate.)
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
                    tg.cancel_scope.cancel()
                    return
                if broken or code != 0:
                    # Truncated: the connection is dropped, as Navidrome does, never a clean
                    # end of a shorter song.
                    log.info("%r: the conversion ended early (exit %s)", title, code)
                    tg.cancel_scope.cancel()
                    return
                while count < limit:  # (short of its estimate: zeros, as Navidrome pads it)
                    await body(bytes(min(limit - count, 1 << 16)))
                await send({"type": "http.response.body", "body": b"", "more_body": False})
                tg.cancel_scope.cancel()

            async with anyio.create_task_group() as tg:
                tg.start_soon(feed)
                tg.start_soon(gone, tg.cancel_scope)
                await answer(tg)
        except _Over:
            pass
        except OSError:
            log.debug("client disconnected")
        finally:
            with anyio.CancelScope(shield=True):
                if process is not None:
                    await _stop(process)
                    conversions.processes.discard(process.pid)
                if body is not None and hasattr(body, "aclose"):
                    with contextlib.suppress(Exception):
                        await body.aclose()
                with contextlib.suppress(Exception):
                    await close()
                self._release()
        if failed and not sent and self.fallback is not None:
            await self.fallback(receive, send)


def _abandoned(
    state: dict[str, bool],
    release: Callable[[], None],
    close: Callable[[], Awaitable[None]],
    background: Callable[[Callable[[], Awaitable[Any]]], None] | None,
) -> None:
    """A conversion let go of without being called or discarded: its place given back and
    its answer closed."""
    if state["taken"]:
        return
    state["taken"] = True
    release()
    if background is not None:
        with contextlib.suppress(Exception):
            background(close)


def has_audio(fmt: str, data: bytes) -> bool:
    """Whether a conversion's output begins with encoded audio, not with its container's
    headers alone (ffmpeg ends with exit 0 and an ID3 tag alone for an input it read to
    the end without finding audio)."""
    if fmt == "mp3":
        start = 0
        if data[:3] == b"ID3" and len(data) >= 10:
            size = 0
            for byte in data[6:10]:
                size = (size << 7) | (byte & 0x7F)
            start = 10 + size + (10 if data[5] & 0x10 else 0)
        return len(data) > start + 1 and data[start] == 0xFF and data[start + 1] & 0xE0 == 0xE0
    if fmt == "aac":
        return len(data) > 1 and data[0] == 0xFF and data[1] & 0xF0 == 0xF0
    return data.count(b"OggS") >= 3  # (Opus: its two header pages, then audio)


class _Over(Exception):
    """A conversion's answer is over before its end (nothing to convert, no ffmpeg)."""


async def _stop(process: Process) -> None:
    """ffmpeg ended: killed if it still runs, and waited for."""
    if process.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
    with anyio.move_on_after(STOP_SECONDS), contextlib.suppress(Exception):
        await process.wait()
    with contextlib.suppress(Exception):
        await process.aclose()


def _number(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0

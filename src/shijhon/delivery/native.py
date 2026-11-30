"""A DASH representation's audio as one native file, known from its first bytes on.

The file is a native FLAC (FLAC), an MP3 (MP3) or a plain fast-start M4A (AAC, ALAC): a
head Shijhon writes, then every media segment's audio (its ``mdat`` payloads, without the
``moof`` and ``mdat`` boxes around them) in order. The head holds everything a reader
needs to play and seek, and the placeholder's tags with the final form's reserve after them
(``finalform.RESERVE``), so the bytes served are the song's library file as they are.

What the head needs is in the init segment and in the first bytes of every media segment
(its ``moof``: how many samples, their sizes and durations, and where its audio begins):

1. ``read_init`` - the init segment: the audio's sample entry, its timescale, its edit;
2. ``Scan`` - one media segment, from ranges of it (``want``/``feed``): usually one range,
   its first ``PREFIX`` bytes; a ``moof`` longer than that, or a segment of several
   fragments, takes more;
3. ``assemble`` - the head and the layout: where each segment's audio is in the file
   (``Native.sizes``, as ``segmented.Layout`` wants them) and in the segment
   (``Native.spans``).

The heads:

- FLAC: ``fLaC``, the init segment's STREAMINFO with the count of samples written in, the
  comments, a seek table with a point where each segment's audio begins (a seek into audio
  not fetched yet waits for one segment), then the reserve as padding;
- MP3: an ID3v2.4 tag with the reserve, then an Info frame (Xing for a variable bitrate)
  with the count of frames and bytes and the table of positions - a zero encoder delay and
  "Lavf", as ffmpeg's stream copy writes it, so that players treat it as they treat a
  joined copy;
- M4A: ``ftyp``, a ``moov`` with ordinary sample tables (a chunk for each segment) and the
  tags in its ``udta``, the real average bitrate in ``esds`` and ``btrt``, then the
  ``mdat`` header.

The tags are written by the repository's own mapping, as every file in final form has them
(``finalform._delivered`` and ``finalform._id3``: ``placeholders/tags.write_delivered``
with the padding stated). Without a recipe the file has no tags (an empty comment block, no
ID3 tag, no ``udta``) and is tagged when it is kept, as any delivery is.

Everything here is a pure function of its arguments: the same init segment, segments and
tags give the same bytes. Nothing is fetched, decoded or decrypted. ``Unsupported`` is
raised for everything this does not write (the caller serves or joins such audio as
before).
"""

from __future__ import annotations

import hashlib
import struct
from collections.abc import Iterator, Sequence
from dataclasses import dataclass

from shijhon.delivery import finalform

PREFIX = 4096  # what is asked of a media segment first
MAX_MOOF = 1024 * 1024  # a movie fragment's header, at most
# Samples in one media segment, and in a whole representation, at most: what is checked
# before a fragment's samples are taken (a 60-second segment of AAC has some 2,800).
MAX_SEGMENT_SAMPLES = 65536
MAX_SAMPLES = 1_000_000

MAX_SEEK_POINTS = 600  # a FLAC's seek points (18 bytes each), at most
FLAC_VENDOR = b"ffmpeg"  # as ffmpeg's bit-exact stream copy writes it
VERSION = 1  # of the files written here: part of their entity tags
# What each kind of audio is written as: its suffix, its content type.
OUTPUTS = {
    "flac": (".flac", "audio/flac"),
    "mp3": (".mp3", "audio/mpeg"),
    "aac": (".m4a", "audio/mp4"),
    "alac": (".m4a", "audio/mp4"),
}
_ENTRIES = {  # the sample entries each kind may have
    "flac": (b"fLaC",),
    "alac": (b"alac",),
    "aac": (b"mp4a",),
    "mp3": (b"mp4a", b".mp3"),
}
_SKIPPED = (b"styp", b"sidx", b"ssix", b"free", b"skip", b"prft", b"emsg")  # beside moof, mdat
_ENCRYPTED = (b"senc", b"saiz", b"saio", b"sinf", b"pssh", b"tenc")


class Unsupported(ValueError):
    """Audio this does not write as a native file; the message says why (no address)."""


# --- boxes -------------------------------------------------------------------------------------


def _boxes(data: bytes, start: int, end: int) -> Iterator[tuple[bytes, int, int, int]]:
    """The boxes between ``start`` and ``end``: (kind, where it begins, where its payload
    begins, its end). Raises ``Unsupported`` for bytes that are not whole boxes."""
    at = start
    while at < end:
        if at + 8 > end:
            raise Unsupported("bytes that are not whole boxes")
        size, kind = struct.unpack_from(">I4s", data, at)
        header = 8
        if size == 1:
            if at + 16 > end:
                raise Unsupported("bytes that are not whole boxes")
            size, header = int(struct.unpack_from(">Q", data, at + 8)[0]), 16
        elif size == 0:
            size = end - at
        if size < header or at + size > end:
            raise Unsupported("bytes that are not whole boxes")
        yield kind, at, at + header, at + size
        at += size


def _children(data: bytes, span: tuple[int, int], kind: bytes) -> list[tuple[int, int]]:
    return [(payload, end) for found, _, payload, end in _boxes(data, *span) if found == kind]


def _only(data: bytes, span: tuple[int, int], kind: bytes) -> tuple[int, int]:
    found = _children(data, span, kind)
    if len(found) != 1:
        raise Unsupported(f"{len(found)} {kind.decode('latin-1')} boxes")
    return found[0]


def _box(kind: bytes, *parts: bytes) -> bytes:
    payload = b"".join(parts)
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


def _full(kind: bytes, version: int, flags: int, *parts: bytes) -> bytes:
    return _box(kind, struct.pack(">I", version << 24 | flags), *parts)


# --- the init segment --------------------------------------------------------------------------


@dataclass(frozen=True)
class Init:
    """What an init segment says of its one audio track."""

    kind: str  # "flac", "mp3", "aac" or "alac"
    track: int
    timescale: int  # the media's (of sample durations)
    entry: bytes  # its sample entry, whole (without ``free`` boxes in it)
    default_duration: int  # of a sample, when a fragment says none (``trex``)
    default_size: int
    media_time: int  # where its edit begins (priming samples); 0 without one
    language: int  # as ``mdhd`` packs it
    # How many sample entries it has: one, or several that describe the same audio (a
    # stream decrypted from one with a sample entry for each key) - a fragment may name
    # any of them.
    entries: int = 1
    # How long its edit lasts, in the media's timescale (rounded); 0: to the media's end
    # (as the init segment of a fragmented file says it) - and as the init segment says it,
    # in the movie's timescale (``movie_edit`` of ``movie_scale``).
    edit: int = 0
    movie_edit: int = 0
    movie_scale: int = 0


def read_init(data: bytes, kind: str) -> Init:
    """The init segment of a representation of ``kind``. Raises ``Unsupported`` for
    anything but one unencrypted audio track with sample entries of that kind - one, or
    several that are the same apart from ``free`` boxes in them (a decrypted stream's, with
    an entry for each key it had)."""
    if kind not in OUTPUTS:
        raise Unsupported("audio of another kind")
    whole = (0, len(data))
    moov = _only(data, whole, b"moov")
    trak = _only(data, moov, b"trak")
    tkhd = _only(data, trak, b"tkhd")
    track = _u32(data, tkhd[0] + (20 if data[tkhd[0]] == 1 else 12), tkhd[1])
    mdia = _only(data, trak, b"mdia")
    hdlr = _only(data, mdia, b"hdlr")
    if data[hdlr[0] + 8 : hdlr[0] + 12] != b"soun":
        raise Unsupported("a track that is not audio")
    mdhd = _only(data, mdia, b"mdhd")
    long = data[mdhd[0]] == 1
    timescale = _u32(data, mdhd[0] + (20 if long else 12), mdhd[1])
    language = struct.unpack_from(">H", data, mdhd[0] + (32 if long else 20))[0]
    stbl = _only(data, _only(data, mdia, b"minf"), b"stbl")
    stsd = _only(data, stbl, b"stsd")
    count = _u32(data, stsd[0] + 4, stsd[1])
    found = list(_boxes(data, stsd[0] + 8, stsd[1]))
    if not count or count != len(found):
        raise Unsupported("sample entries that are not what their count says")
    entry = b""
    for entry_kind, _, entry_payload, entry_end in found:
        if entry_kind in (b"enca", b"encv"):
            raise Unsupported("encrypted audio")
        if entry_kind not in _ENTRIES[kind]:
            raise Unsupported("a sample entry of another kind")
        if (
            entry_end - entry_payload < 28
            or data[entry_payload + 8 : entry_payload + 10] != b"\0\0"
        ):
            raise Unsupported("a sample entry of another version")  # (QuickTime's 1 and 2)
        inner: list[bytes] = []
        for inner_kind, inner_at, _, inner_end in _boxes(data, entry_payload + 28, entry_end):
            if inner_kind in _ENCRYPTED:
                raise Unsupported("encrypted audio")
            if inner_kind not in (b"free", b"skip"):  # (a decrypted stream's: its scheme)
                inner.append(data[inner_at:inner_end])
        made = _box(entry_kind, data[entry_payload : entry_payload + 28], *inner)
        if entry and made != entry:
            raise Unsupported("sample entries that describe different audio")
        entry = made
    duration = size = 0
    for mvex in _children(data, moov, b"mvex"):
        for trex in _children(data, mvex, b"trex"):
            if _u32(data, trex[0] + 4, trex[1]) == track:
                index, duration, size = struct.unpack_from(">III", data, trex[0] + 8)
                if not 1 <= index <= count:
                    raise Unsupported("a sample entry that is not there")
    mvhd = _only(data, moov, b"mvhd")
    movie_scale = _u32(data, mvhd[0] + (20 if data[mvhd[0]] == 1 else 12), mvhd[1])
    media_time = edit = lasts = 0
    for edts in _children(data, trak, b"edts"):
        for elst in _children(data, edts, b"elst"):
            media_time, lasts = _edit(data, elst)
            if lasts and not movie_scale:
                raise Unsupported("an edit of a movie without a timescale")
            edit = round(lasts * timescale / movie_scale) if lasts else 0
    if not timescale or not track:
        raise Unsupported("an init segment without a timescale or a track")
    return Init(
        kind, track, timescale, entry, duration, size, media_time, language, count, edit,
        lasts if edit else 0, movie_scale,
    )  # fmt: skip


def _edit(data: bytes, elst: tuple[int, int]) -> tuple[int, int]:
    """Where the one edit of an edit list begins in the media (its priming samples), and
    how long it lasts in the movie's timescale (0: to the end)."""
    at, end = elst
    long = data[at] == 1
    count = _u32(data, at + 4, end)
    if count == 0:
        return 0, 0
    if count != 1 or at + 8 + (20 if long else 12) > end:
        raise Unsupported("an edit list of several edits")
    if long:
        lasts, media_time, rate = struct.unpack_from(">QqI", data, at + 8)
    else:
        lasts, media_time, rate = struct.unpack_from(">IiI", data, at + 8)
    if media_time < 0 or rate != 0x10000:
        raise Unsupported("an edit list that is not one plain edit")
    return int(media_time), int(lasts)


def _u32(data: bytes, at: int, end: int) -> int:
    if at + 4 > end:
        raise Unsupported("a box too short")
    return int(struct.unpack_from(">I", data, at)[0])


# --- a media segment ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Scanned:
    """What the first bytes of a media segment told."""

    size: int  # the whole segment's
    spans: tuple[tuple[int, int], ...]  # where its audio is in it: (begin, end) of each mdat's
    sizes: tuple[int, ...]  # its samples' sizes
    durations: tuple[tuple[int, int], ...]  # their durations, as runs: (how many, each)
    time: int | None  # when its first sample is decoded (``tfdt``), when it says
    first: bytes  # its audio's first bytes, as many as were asked for
    read: int  # how many bytes were read for this ...
    requests: int  # ... in how many ranges

    @property
    def payload(self) -> int:
        return sum(end - begin for begin, end in self.spans)

    @property
    def units(self) -> int:
        return sum(count * each for count, each in self.durations)


class Scan:
    """One media segment read by ranges of it: ``want`` is the range to ask for next (first
    and last byte), ``feed`` takes its answer, until ``want`` is None; then ``result``.
    ``first``: how many of its audio's first bytes to keep (an MP3 frame header)."""

    def __init__(self, init: Init, *, prefix: int = PREFIX, first: int = 0) -> None:
        self._init = init
        self._prefix = max(16, prefix)
        self._first = first
        self._base = 0  # where the bytes held begin in the segment
        self._held = b""
        self._at = 0  # the next box
        self._total: int | None = None
        self._want: tuple[int, int] | None = (0, self._prefix - 1)
        self._spans: list[tuple[int, int]] = []
        self._sizes: list[int] = []
        self._durations: list[tuple[int, int]] = []
        self._time: int | None = None
        self._pending: tuple[int, int] | None = None  # the audio a moof described, not yet met
        self._kept = b""
        self._read = 0
        self._requests = 0

    def want(self) -> tuple[int, int] | None:
        return self._want

    @property
    def fragments(self) -> int:
        """How many movie fragments' audio it met so far."""
        return len(self._spans)

    def feed(self, first: int, data: bytes, total: int) -> None:
        """Bytes of the segment from ``first`` (the range ``want`` named, or its beginning
        when the segment ends before), of a segment ``total`` bytes long."""
        if self._want is None or first != self._want[0] or not data:
            raise Unsupported("another range than the one asked for")
        if self._total not in (None, total) or first + len(data) > total:
            raise Unsupported("a segment of another size")
        self._total = total
        self._read += len(data)
        self._requests += 1
        if first == self._base + len(self._held):
            self._held += data
        else:
            self._base, self._held = first, data
        self._want = None
        self._advance()

    def result(self) -> Scanned:
        if self._want is not None or self._total is None:
            raise Unsupported("a segment not read to its end")
        return Scanned(
            self._total, tuple(self._spans), tuple(self._sizes), tuple(self._durations),
            self._time, self._kept, self._read, self._requests,
        )  # fmt: skip

    def _has(self, start: int, end: int) -> bool:
        """Whether the bytes ``start`` to ``end`` (up to the segment's end) are held; else
        they are asked for, with what usually follows them."""
        assert self._total is not None
        end = min(end, self._total)
        have = self._base + len(self._held)
        if self._base <= start and end <= have:
            return True
        begin = have if self._base <= start <= have else start
        last = max(end + 24 + self._first, begin + (self._prefix if begin == start else 0))
        self._want = (begin, min(last, self._total) - 1)
        return False

    def _bytes(self, start: int, end: int) -> bytes:
        return self._held[start - self._base : end - self._base]

    def _advance(self) -> None:
        total = self._total
        assert total is not None
        while self._at < total:
            at = self._at
            if at + 8 > total:
                raise Unsupported("a segment that is not whole boxes")
            # (A box's 8 bytes of header - 16 with a 64-bit size -, not more: a segment
            # answered up to its audio's first byte, and no further, is read whole.)
            if not self._has(at, at + 8):
                return
            size, kind = struct.unpack_from(">I4s", self._bytes(at, at + 8))
            header = 8
            if size == 1:
                if at + 16 > total:
                    raise Unsupported("a segment that is not whole boxes")
                if not self._has(at, at + 16):
                    return
                size, header = int(struct.unpack(">Q", self._bytes(at + 8, at + 16))[0]), 16
            elif size == 0:
                size = total - at
            if size < header or at + size > total:
                raise Unsupported("a segment that is not whole boxes")
            if kind == b"moof":
                if self._pending is not None:
                    raise Unsupported("a movie fragment without its audio")
                if size > MAX_MOOF:
                    raise Unsupported("a movie fragment's header over the size limit")
                if not self._has(at, at + size):
                    return
                self._pending = self._fragment(self._bytes(at, at + size), at)
            elif kind == b"mdat":
                if self._pending != (at + header, at + size):
                    raise Unsupported("audio that is not its fragment's whole mdat")
                if self._first and not self._spans:
                    if not self._has(at + header, at + header + self._first):
                        return
                    self._kept = self._bytes(at + header, at + header + self._first)
                self._spans.append((at + header, at + size))
                self._pending = None
            elif kind not in _SKIPPED:
                raise Unsupported("a segment with another box")
            self._at = at + size
        if self._pending is not None or not self._spans:
            raise Unsupported("a segment without audio")

    def _fragment(self, moof: bytes, at: int) -> tuple[int, int]:
        """A ``moof`` box's samples taken; where their data is in the segment (begin,
        end), which has to be the whole ``mdat`` that follows."""
        init = self._init
        begin = end = -1
        trafs = 0
        for kind, _, payload, stop in _boxes(moof, 8, len(moof)):
            if kind != b"traf":
                if kind in _ENCRYPTED:
                    raise Unsupported("encrypted audio")
                continue
            trafs += 1
            if trafs > 1:
                raise Unsupported("a fragment of several tracks")
            duration, size = init.default_duration, init.default_size
            seen = False
            for inner, _, start, finish in _boxes(moof, payload, stop):
                if inner in _ENCRYPTED:
                    raise Unsupported("encrypted audio")
                if inner == b"tfhd":
                    flags = _u32(moof, start, finish) & 0xFFFFFF
                    if _u32(moof, start + 4, finish) != init.track:
                        raise Unsupported("a fragment of another track")
                    if flags & 0x000001:  # (an offset into a file this segment is not)
                        raise Unsupported("a fragment with a base data offset")
                    cursor = start + 8
                    if flags & 0x000002:
                        if not 1 <= _u32(moof, cursor, finish) <= init.entries:
                            raise Unsupported("a sample entry that is not there")
                        cursor += 4
                    if flags & 0x000008:
                        duration = _u32(moof, cursor, finish)
                        cursor += 4
                    if flags & 0x000010:
                        size = _u32(moof, cursor, finish)
                    seen = True
                elif inner == b"tfdt":
                    long = moof[start] == 1
                    if self._time is None and start + (12 if long else 8) <= finish:
                        self._time = int(
                            struct.unpack_from(">Q" if long else ">I", moof, start + 4)[0]
                        )
                elif inner == b"trun":
                    if not seen:
                        raise Unsupported("a run before its track's header")
                    flags = _u32(moof, start, finish) & 0xFFFFFF
                    count = _u32(moof, start + 4, finish)
                    cursor = start + 8
                    if flags & 0x000001:
                        offset = (
                            struct.unpack_from(">i", moof, cursor)[0]
                            if cursor + 4 <= finish
                            else -1
                        )
                        here = at + offset  # (from the moof's first byte: its base)
                        cursor += 4
                    else:
                        here = end
                    if (end >= 0 and here != end) or here < 0:
                        raise Unsupported("runs whose audio is not in one piece")
                    total = self._total or 0
                    if len(self._sizes) + count > min(MAX_SEGMENT_SAMPLES, total):
                        raise Unsupported("more samples than a segment holds")
                    if begin < 0:
                        begin = here
                    if flags & 0x000004:
                        cursor += 4
                    each = 4 * sum(1 for bit in (0x100, 0x200, 0x400, 0x800) if flags & bit)
                    if cursor + count * each > finish:
                        raise Unsupported("a run too short for its samples")
                    length = 0
                    for _ in range(count):
                        one = duration
                        if flags & 0x100:
                            one = int(struct.unpack_from(">I", moof, cursor)[0])
                            cursor += 4
                        large = size
                        if flags & 0x200:
                            large = int(struct.unpack_from(">I", moof, cursor)[0])
                            cursor += 4
                        cursor += 4 * bool(flags & 0x400)
                        if flags & 0x800:
                            if struct.unpack_from(">I", moof, cursor)[0]:
                                raise Unsupported("samples with composition offsets")
                            cursor += 4
                        if large <= 0:
                            raise Unsupported("a sample of no size")
                        self._sizes.append(large)
                        length += large
                        if self._durations and self._durations[-1][1] == one:
                            self._durations[-1] = (self._durations[-1][0] + 1, one)
                        else:
                            self._durations.append((1, one))
                    end = here + length
        if begin < 0 or end <= begin:
            raise Unsupported("a fragment without samples")
        return begin, end


def check(init: Init, told: Scanned, segment: bytes) -> None:
    """A media segment fetched whole is the one its first bytes told of: the same size, the
    same audio in the same places. Raises ``Unsupported`` otherwise (another file)."""
    scan = Scan(init, prefix=max(16, len(segment)), first=len(told.first))
    scan.feed(0, segment, len(segment))
    found = scan.result()
    same = (found.size, found.spans, found.sizes, found.durations, found.time, found.first) == (
        told.size, told.spans, told.sizes, told.durations, told.time, told.first
    )  # fmt: skip
    if not same:
        raise Unsupported("a segment that is not the one its first bytes told of")


# --- the whole file ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Native:
    """The native file of a representation: ``head`` first, then each media segment's
    audio. ``sizes``: how many bytes of each (what ``segmented.Layout`` takes as its
    segments' sizes); ``spans``: where they are in each segment as it is fetched."""

    kind: str  # the audio's: "flac", "mp3", "aac" or "alac"
    suffix: str
    content_type: str
    head: bytes
    sizes: tuple[int, ...]
    spans: tuple[tuple[tuple[int, int], ...], ...]
    total: int
    seconds: float  # the audio's length, as the file says it
    # The only bytes that may change when its tags do, as ``finalform.Prepared``
    # states them: an MP3's ID3 tag, a FLAC's metadata blocks, an M4A's ``moov``.
    tag_space: tuple[int, int]
    # What the keep is told of it (``finalform.Prepared``); None: written without tags.
    form: finalform.Prepared | None = None
    # A FLAC file's padding after its tags (``finalform.RESERVE``, or a byte more when the
    # file would have had the silent placeholder's size): a play that goes on by a renewed
    # link has its file made with the same. None: other formats.
    padding: int | None = None

    def payload(self, index: int, segment: bytes) -> bytes:
        """Media segment ``index``'s audio, from the whole segment as it was fetched."""
        return b"".join(segment[begin:end] for begin, end in self.spans[index])


def assemble(
    init: Init,
    scans: Sequence[Scanned],
    recipe: finalform.Recipe | None,
    *,
    not_size: int | None = None,
    padding: int | None = None,
) -> Native:
    """The native file of the media segments ``scans`` tell of, in their order, with the
    placeholder's tags (``recipe``; None: none). ``not_size``: a size the file must not
    have - a FLAC that takes the place of a file of that size gets a byte more padding, as
    direct links' final forms do; ``padding``: a FLAC's padding as a play began with it
    (then ``not_size`` is not looked at)."""
    if not scans:
        raise Unsupported("no media segments")
    expected = scans[0].time
    for scan in scans:
        if not scan.sizes:
            raise Unsupported("a segment without samples")
        if expected is not None and scan.time is not None and scan.time != expected:
            raise Unsupported("segments that do not follow each other")
        expected = None if expected is None or scan.time is None else expected + scan.units
    if sum(len(scan.sizes) for scan in scans) > MAX_SAMPLES:
        raise Unsupported("more samples than a plain file is written of")
    sizes = tuple(scan.payload for scan in scans)
    audio = sum(sizes)
    units = sum(scan.units for scan in scans)
    if units <= 0 or units >= 2**32 or audio >= 2**32 - 16:
        raise Unsupported("audio too long for a plain file")
    # (An edit that ends the audio early: a FLAC or an MP3 file cannot say it. Compared in
    # the timescales the init segment states, exactly.)
    shown = (units - init.media_time) * init.movie_scale
    early = init.movie_edit * init.timescale < shown
    if init.movie_edit and init.kind in ("flac", "mp3") and early:
        raise Unsupported("an edit that ends before the audio does")
    chosen: int | None = None
    if init.kind == "flac":
        chosen = finalform.RESERVE if padding is None else padding
        head, space = _flac_head(init, scans, recipe, chosen)
        if padding is None and not_size is not None and len(head) + audio == not_size:
            chosen += 1
            head, space = _flac_head(init, scans, recipe, chosen)
        seconds = units / init.timescale
    elif init.kind == "mp3":
        head, space, seconds = _mp3_head(init, scans, recipe)
    else:
        head, space = _mp4_head(init, scans, recipe)
        seconds = _shown(init, units) / init.timescale
    suffix, content_type = OUTPUTS[init.kind]
    form = None
    if recipe is not None:
        form = finalform.Prepared(suffix.removeprefix("."), recipe.tags, space)
    return Native(
        init.kind, suffix, content_type, head, sizes, tuple(scan.spans for scan in scans),
        len(head) + audio, seconds, space, form, chosen,
    )  # fmt: skip


def etag(
    scope: str,
    head: bytes,
    segments: Sequence[tuple[int, str | None, int | None]],
    link: str | None,
) -> str:
    """A native file served at once's strong entity tag, known before its audio is -
    Shijhon's own kind (``sf-``), as every file in final form has - a hash of the file
    at the add-on (``scope``: the add-on, its settings, its track and the quality), the
    head (the tags as written, every sample's size and place), and every segment's size,
    place in its resource (a byte range's first byte; None for a file of its own) and
    strong ETag - which, by the add-on protocol, names the same bytes on every link. A
    segment without a strong ETag makes the exact ``link`` part of it (as for any file
    without one: the same link and size are one file); None when every segment has one, so
    that a renewed link gives the same tag."""
    digest = hashlib.sha256(b"shijhon dash native %d\n" % VERSION)
    for part in (scope.encode(), head, (link or "").encode("utf-8", "surrogatepass")):
        digest.update(len(part).to_bytes(8, "big") + part)
    for size, validator, at in segments:
        told = (validator or "").encode("utf-8", "replace")
        digest.update(struct.pack(">QqH", size, -1 if at is None else at, len(told)) + told)
    return f'"sf-{digest.hexdigest()[:32]}"'


# --- FLAC --------------------------------------------------------------------------------------


def _flac_head(
    init: Init, scans: Sequence[Scanned], recipe: finalform.Recipe | None, padding: int
) -> tuple[bytes, tuple[int, int]]:
    """``fLaC``, the stream's STREAMINFO (the init segment's, with the count of samples
    written in), the comments, a seek table (a point where each segment's audio begins),
    then ``padding``: the tags as ``write_delivered`` writes them, with the padding stated -
    or, without a recipe, an empty comment block (ffmpeg's vendor text) and the padding."""
    info = bytearray(_streaminfo(init.entry))
    rate = int.from_bytes(info[10:13], "big") >> 4
    if not rate:
        raise Unsupported("a FLAC stream without a sample rate")
    units = sum(scan.units for scan in scans)

    def in_samples(time: int) -> int:  # (a time of the media's timescale, in samples)
        if time * rate % init.timescale:
            raise Unsupported("segments that do not begin on a sample")
        return time * rate // init.timescale

    samples = in_samples(units)
    if samples >= 2**36:
        raise Unsupported("audio too long for a plain file")
    time = 0
    for scan in scans:  # (every segment's start, not only those with a seek point)
        in_samples(time)
        time += scan.units
    info[13] = (info[13] & 0xF0) | (samples >> 32)
    info[14:18] = (samples & 0xFFFFFFFF).to_bytes(4, "big")
    comments = len(FLAC_VENDOR).to_bytes(4, "little") + FLAC_VENDOR + bytes(4)
    blocks = [(0, bytes(info)), (4, comments)]
    # (Seek points count samples: a segment that does not begin on one is refused above.)
    step = -(-len(scans) // MAX_SEEK_POINTS)
    points, time, offset = [], 0, 0
    for number, scan in enumerate(scans):
        if number % step == 0:
            frame = in_samples(scan.durations[0][1])
            points.append(struct.pack(">QQH", in_samples(time), offset, min(frame, 0xFFFF)))
        time += scan.units
        offset += scan.payload
    blocks.append((3, b"".join(points)))
    if not 0 <= padding < 2**24:
        raise Unsupported("a padding too large for a FLAC")
    if recipe is None:
        blocks.append((1, bytes(padding)))
    plain = b"fLaC" + b"".join(
        bytes([code | (0x80 if at == len(blocks) - 1 else 0)]) + len(data).to_bytes(3, "big") + data
        for at, (code, data) in enumerate(blocks)
    )
    if recipe is None:
        return plain, (0, len(plain))
    head = finalform._delivered(plain, ".flac", recipe, lambda info: padding)
    if head[: 4 + 4 + 34] != plain[: 4 + 4 + 34]:
        raise Unsupported("tags that changed the stream information")
    return head, (0, len(head))  # (all its metadata blocks: what a later tag write rewrites)


def _streaminfo(entry: bytes) -> bytes:
    """The 34 bytes of STREAMINFO in a ``fLaC`` sample entry's ``dfLa`` box."""
    for kind, _, payload, end in _boxes(entry, 8 + 28, len(entry)):
        if kind == b"dfLa":
            if end - payload < 4 + 4 + 34 or entry[payload + 4] & 0x7F != 0:
                break
            if int.from_bytes(entry[payload + 5 : payload + 8], "big") != 34:
                break
            return entry[payload + 8 : payload + 8 + 34]
    raise Unsupported("a FLAC sample entry without its STREAMINFO")


# --- MP3 ---------------------------------------------------------------------------------------

_BITRATES = {  # kbit/s of layer III, by the header's index
    1: (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),  # MPEG-1
    2: (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),  # MPEG-2 and 2.5
}
_RATES = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}


def _mp3_head(
    init: Init, scans: Sequence[Scanned], recipe: finalform.Recipe | None
) -> tuple[bytes, tuple[int, int], float]:
    """An ID3v2.4 tag with the reserve as its padding (none without a recipe), then a
    Xing/Info frame as ffmpeg's MP3 files have one: how many frames, how many bytes, where
    each hundredth of the audio begins, and the encoder's delay and padding as zeros, as
    ffmpeg's stream copy writes them (the owner's decision: MP3 files as before)."""
    tag = finalform._id3(recipe)[0] if recipe is not None else b""
    header = scans[0].first[:4]
    if len(header) < 4:
        raise Unsupported("an MP3 segment whose first frame was not read")
    word = int.from_bytes(header, "big")
    version, layer = (word >> 19) & 3, (word >> 17) & 3
    index, rate_index = (word >> 12) & 15, (word >> 10) & 3
    if word >> 21 != 0x7FF or version == 1 or layer != 1 or index in (0, 15) or rate_index == 3:
        raise Unsupported("audio that does not begin with an MP3 frame")
    family = 1 if version == 3 else 2
    rate = _RATES[version][rate_index]
    per_frame = 1152 if family == 1 else 576
    sizes = [size for scan in scans for size in scan.sizes]
    frames = len(sizes)
    seconds = frames * per_frame / rate
    own = (144 if family == 1 else 72) * _BITRATES[family][index] * 1000 // rate + ((word >> 9) & 1)
    if sizes[0] != own:
        raise Unsupported("samples that are not single MP3 frames")
    mono = (word >> 6) & 3 == 3
    side = (17 if mono else 32) if family == 1 else (9 if mono else 17)
    needed = 4 + side + 120 + 36

    def frame_size(bitrate: int) -> int:
        return (144 if family == 1 else 72) * bitrate * 1000 // rate

    constant = max(sizes) - min(sizes) <= 1  # (a padding byte apart: one bitrate)
    if not (constant and frame_size(_BITRATES[family][index]) >= needed):
        index = next((i for i in range(1, 15) if frame_size(_BITRATES[family][i]) >= needed), 0)
        if not index:
            raise Unsupported("an MP3 stream too small for its Info frame")
    size = frame_size(_BITRATES[family][index])
    # The first frame's header: no CRC, the bitrate chosen, no padding, not private.
    word = (word | 0x00010000) & ~0x0000F300 | index << 12
    audio = sum(sizes)
    total = size + audio
    toc, before, done = [], 0, 0
    for hundredth in range(100):
        upto = hundredth * frames // 100
        before += sum(sizes[done:upto])
        done = upto
        toc.append(min(255, (size + before) * 256 // total))
    frame = bytearray(size)
    frame[0:4] = word.to_bytes(4, "big")
    at = 4 + side
    frame[at : at + 4] = b"Info" if constant else b"Xing"
    frame[at + 4 : at + 16] = struct.pack(">III", 0xF, frames, total)
    frame[at + 16 : at + 116] = bytes(toc)
    at += 120  # (after the quality: 0)
    frame[at : at + 4] = b"Lavf"  # (what makes readers take the delay as ffmpeg's files': theirs)
    # (The encoder's delay and padding, at + 21, stay zero.)
    frame[at + 28 : at + 32] = total.to_bytes(4, "big")
    # (The audio's CRC, at + 32, stays 0: the audio is not there yet.)
    frame[at + 34 : at + 36] = _crc16(bytes(frame[: at + 34])).to_bytes(2, "big")
    return tag + bytes(frame), (0, len(tag)), seconds


def _crc16(data: bytes) -> int:
    """CRC-16 as the Info frame's own checksum is (polynomial 0xA001, from 0)."""
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = crc >> 1 ^ 0xA001 if crc & 1 else crc >> 1
    return crc


# --- M4A (AAC, ALAC) ---------------------------------------------------------------------------

_MATRIX = struct.pack(">9I", 0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000)


def _mp4_head(
    init: Init, scans: Sequence[Scanned], recipe: finalform.Recipe | None
) -> tuple[bytes, tuple[int, int]]:
    """``ftyp``, a ``moov`` with ordinary sample tables - every sample's size, a chunk for
    each segment - and the tags (none without a recipe), then the ``mdat`` header: the
    audio follows as it is."""
    scale = init.timescale
    units = sum(scan.units for scan in scans)
    shown = _shown(init, units)  # (without the priming samples; as long as the edit says)
    sizes = [size for scan in scans for size in scan.sizes]
    audio = sum(sizes)
    durations: list[tuple[int, int]] = []
    for scan in scans:
        for count, each in scan.durations:
            if durations and durations[-1][1] == each:
                durations[-1] = (durations[-1][0] + count, each)
            else:
                durations.append((count, each))
    chunks: list[tuple[int, int]] = []  # (the first chunk of a run, the samples in each)
    for number, scan in enumerate(scans, 1):
        if not chunks or chunks[-1][1] != len(scan.sizes):
            chunks.append((number, len(scan.sizes)))
    average = audio * 8 * scale // units
    peak = max(max(scan.payload * 8 * scale // scan.units for scan in scans if scan.units), average)
    entry = _with_bitrates(init.entry, average, peak)
    uniform = sizes[0] if len(set(sizes)) == 1 else 0
    tables = [
        _full(b"stsd", 0, 0, struct.pack(">I", 1), entry),
        _full(b"stts", 0, 0, struct.pack(">I", len(durations)),
              *(struct.pack(">II", count, each) for count, each in durations)),
        _full(b"stsc", 0, 0, struct.pack(">I", len(chunks)),
              *(struct.pack(">III", first, count, 1) for first, count in chunks)),
        _full(b"stsz", 0, 0, struct.pack(">II", uniform, len(sizes)),
              b"" if uniform else struct.pack(f">{len(sizes)}I", *sizes)),
    ]  # fmt: skip

    edit = struct.pack(">IIiI", 1, shown, init.media_time, 0x10000)

    def moov(first: int) -> bytes:
        offsets, at = [], first
        for scan in scans:
            offsets.append(at)
            at += scan.payload
        stbl = [
            *tables,
            _full(b"stco", 0, 0, struct.pack(f">I{len(offsets)}I", len(offsets), *offsets)),
        ]
        if init.kind == "aac":  # (a decoder starts one sample early: as ffmpeg writes it)
            stbl.append(_full(b"sgpd", 1, 0, b"roll", struct.pack(">IIh", 2, 1, -1)))
            stbl.append(_full(b"sbgp", 0, 0, b"roll", struct.pack(">III", 1, len(sizes), 1)))
        trak = _box(
            b"trak",
            _full(b"tkhd", 0, 3, struct.pack(">IIIII", 0, 0, 1, 0, shown), bytes(8),
                  struct.pack(">HHHH", 0, 1, 0x0100, 0), _MATRIX, bytes(8)),
            _box(b"edts", _full(b"elst", 0, 0, edit)),
            _box(
                b"mdia",
                _full(b"mdhd", 0, 0, struct.pack(">IIIIHH", 0, 0, scale, units, init.language, 0)),
                _full(b"hdlr", 0, 0, bytes(4), b"soun", bytes(12), b"SoundHandler\0"),
                _box(
                    b"minf",
                    _full(b"smhd", 0, 0, bytes(4)),
                    _box(b"dinf", _full(b"dref", 0, 0, struct.pack(">I", 1), _full(b"url ", 0, 1))),
                    _box(b"stbl", *stbl),
                ),
            ),
        )  # fmt: skip
        mvhd = _full(
            b"mvhd", 0, 0, struct.pack(">IIIIIH", 0, 0, scale, shown, 0x10000, 0x0100),
            bytes(10), _MATRIX, bytes(24), struct.pack(">I", 2),
        )  # fmt: skip
        return _box(b"moov", mvhd, trak)

    ftyp = _box(b"ftyp", b"isom", struct.pack(">I", 0x200), b"isomiso2mp41")
    mdat = struct.pack(">I4s", 8 + audio, b"mdat")
    plain = ftyp + moov(0) + mdat
    head = ftyp + moov(len(plain)) + mdat
    if recipe is not None:
        head = finalform._delivered(head, ".m4a", recipe)  # (with the final form's reserve)
    # (Mutagen moved the chunk offsets by what it put in: checked, not trusted.)
    if not head.endswith(mdat) or _first_chunk(head) != len(head):
        raise Unsupported("tags that moved the audio elsewhere than expected")
    return head, (len(ftyp), len(head) - len(mdat))  # (its moov: where Mutagen writes tags)


def _shown(init: Init, units: int) -> int:
    """How much of the media the edit shows (in its timescale): from its start (the
    priming samples left out) to the end, or for as long as it lasts."""
    shown = units - min(init.media_time, units)
    return min(shown, init.edit) if init.edit else shown


def _first_chunk(head: bytes) -> int:
    """The first chunk offset of a head that ends with its ``mdat`` header."""
    moov = _only(head, (0, len(head) - 8), b"moov")
    mdia = _only(head, _only(head, moov, b"trak"), b"mdia")
    stbl = _only(head, _only(head, mdia, b"minf"), b"stbl")
    stco = _only(head, stbl, b"stco")
    return _u32(head, stco[0] + 8, stco[1])


def _with_bitrates(entry: bytes, average: int, peak: int) -> bytes:
    """A sample entry with the audio's real bitrates where it states nominal ones: in
    ``esds`` (which tag readers show) and ``btrt``, as ffmpeg's plain files have them."""
    out = bytearray(entry)
    for kind, _, payload, end in _boxes(entry, 8 + 28, len(entry)):
        if kind == b"btrt" and end - payload >= 12:
            struct.pack_into(">II", out, payload + 4, peak, average)
        elif kind == b"esds":
            at = _decoder_config(entry, payload + 4, end)
            if at is not None:
                struct.pack_into(">II", out, at + 5, peak, average)
    return bytes(out)


def _decoder_config(data: bytes, at: int, end: int) -> int | None:
    """Where the DecoderConfigDescriptor's fields begin in an ``esds`` box's payload."""

    def descriptor(at: int) -> tuple[int, int, int] | None:  # (its tag, its fields, its end)
        if at >= end:
            return None
        tag, at, size = data[at], at + 1, 0
        for _ in range(4):
            if at >= end:
                return None
            byte, at = data[at], at + 1
            size = size << 7 | byte & 0x7F
            if not byte & 0x80:
                break
        return tag, at, min(end, at + size)

    found = descriptor(at)
    if found is None or found[0] != 0x03 or found[1] + 3 > end:
        return None
    flags = data[found[1] + 2]
    at = found[1] + 3 + (2 if flags & 0x80 else 0) + (2 if flags & 0x20 else 0)
    if flags & 0x40:
        if at >= end:
            return None
        at += 1 + data[at]
    found = descriptor(at)
    if found is None or found[0] != 0x04 or found[1] + 13 > found[2]:
        return None
    return found[1]

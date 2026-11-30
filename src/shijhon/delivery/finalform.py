"""A placeholder's audio in its final library form, made while it is served.

Navidrome serves a song as one file whose bytes, offsets and size never change, and
players are built on that: they ask for the rest of a file with bare ranges and join the
answers. So an add-on's file is not passed on as it is and tagged later (another file, at
other offsets): what a client is sent is already the song's library file - the add-on's
audio with the placeholder's tags written in (``placeholders/tags.write_delivered``'s
mapping; the file's own tags, covers and pictures go, as there) - and once all of it came,
exactly those bytes are put in the library (``delivery/retain.py``).

A **plan** says how the output is laid out over one file at an add-on: the bytes Shijhon
writes itself (the tags) and the spans of the source that pass as they are. It is made from
the source's first bytes alone (``planning``: a generator that asks for the spans it needs),
so the first byte never waits for the song, and a range of the output maps to ranges of the
source.

- **A tag space of its own.** The tags are followed by ``RESERVE`` bytes of padding that
  Shijhon states itself; Mutagen never chooses or changes a padding here. Tags that change
  before the song is kept are written into that space (``settled``): the file's size and
  every audio offset stay.
- **Deterministic.** The same source and the same tags give the same bytes, so a later
  request - after a restart too - gets the same file again.

What is planned, by the source's own first bytes:

- MP3: a new ID3v2.4 tag in place of the file's own (10 bytes tell its size); an ID3v1
  tag at its end is replaced in its 128 bytes by one of the same tags, when the stream
  reaches it.
- Native FLAC: its metadata blocks without comments, pictures and padding, then the tags
  and the reserve.
- M4A with ``moov`` first: the ``moov`` with the tags, its chunk offsets moved by Mutagen.
- M4A with ``moov`` last: the audio passes as it is, and the file is stated ``room`` bytes
  longer; the ``moov``, when it comes, gets the tags and exactly that much more.
- Ogg Opus and Ogg Vorbis: the header pages written anew in as many pages as before, so
  that no later page changes.

A source whose size is not told is planned too, where only its first part is rewritten
(not an M4A whose ``moov`` comes last): its output's size is then not known either until
it ends. Everything else is not planned (``Unplanned``) and is served and kept as before.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import struct
from collections.abc import Callable, Generator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import mutagen
from mutagen._vorbis import VCommentDict
from mutagen.id3 import ID3, MakeID3v1
from mutagen.mp4 import MP4Tags
from mutagen.ogg import OggPage

from shijhon.delivery.length import _boxes, _frame
from shijhon.placeholders import tags as tagging

VERSION = 1  # of the layouts written here: part of every output's identity
RESERVE = 4096  # bytes of tag space kept free after the tags
# The most of a source that a plan holds in memory (its metadata blocks, its "moov", its
# header pages): a source that needs more is not planned.
HEAD_LIMIT = 4 * 2**20
SNIFF = 64  # a source's first bytes, which tell its format
_MP3_PROBE = 2048  # an MP3's first frame (1.7 KB at most) and the next one's header
_ZEROS = 4096  # zero bytes some files have between their tag and their audio
_BLOCKS = 128  # a FLAC file's metadata blocks, an MP4's boxes before its audio: at most
_PAGE = 255 * 255  # an Ogg page's data at most
TRAILER = 128  # an ID3v1 tag, at an MP3 file's end
# Of a source's audio, from where it starts: read with every plan, for what tells one file
# from another beside its size and strong ETag (``Plan.head``).
EVIDENCE = 4096

Need = tuple[int, int]  # (offset, size): a span of the source a plan asks for
# Asked by a FLAC file's plan in place of a span: the silent placeholder's size - 8 bytes,
# big-endian, or none when it is not known. The output never has that size, so that a scan
# that read the new file at the placeholder's path is told from one that did not
# (``tags.write_flac``); the swap's own check stays the authority.
SILENT: Need = (-1, 0)
# Told by a plan in place of a span, with a size: so many more bytes of the source are known
# not to be in the output (its own tag, a picture) - the audio lies that much further on in
# the source than the output's offsets say (answered with nothing: ``formed.Reads``
# asks for the audio from further on at once).
SKIPPED = -2


class Unplanned(Exception):
    """The source is not served in final form: another format or layout (why)."""


class _NoRoom(Exception):
    """The tags do not fit in the file's tag space."""


@dataclass(frozen=True)
class Recipe:
    """What a source is made the song's file with: the placeholder's tags (its row's
    JSON)."""

    tags: str

    def comments(self) -> dict[str, list[str]]:
        return _comments(json.loads(self.tags))


def _comments(comments: Mapping[str, list[str]]) -> dict[str, list[str]]:
    return {k: list(v) for k, v in comments.items() if k != tagging.MARKER_SILENCE}


@dataclass(frozen=True)
class Piece:
    """A span of the output from ``at``: ``data``, or as many bytes of the source from
    ``source`` (``size`` None: to the source's end, which is not known). ``swap``: the
    source's span is an MP3 file's last 128 bytes - when they are an ID3v1 tag (they begin
    with "TAG"), the output has ``swap`` in their place; ``skip``: where in those 128 bytes
    a piece cut to a range begins."""

    at: int
    size: int | None
    data: bytes | None = None
    source: int = 0
    swap: bytes | None = None
    skip: int = 0


@dataclass(frozen=True)
class Prepared:
    """A whole file in final form, as the keep is told of it: its format, the tags written
    in, and its tag space (the only bytes that may change when its tags do)."""

    kind: str
    tags: str
    space: tuple[int, int]


@dataclass(eq=False)
class Outcome:
    """Whether a whole output carries the tags, for the keep: what it is told of the file
    (``prepared``) once that is so - at once for most plans; for an M4A whose ``moov``
    comes last, once its tail was made with them (None until then, and for good when its
    ``moov`` took none). Shared by a plan and by what names its output
    (``formed.Final``), which outlives the plan."""

    prepared: Prepared | None = None


@dataclass(eq=False)
class Handed:
    """A whole file handed over to be kept in final form: what it was made of
    (``prepared`` - only a file whose preparation succeeded is handed over so), and, told
    back by the swap that put it in the library, how it went in (``how``: "as served" -
    not a byte changed -, "in its tag space", or None: tagged anew)."""

    prepared: Prepared
    how: str | None = None


@dataclass(eq=False)
class Plan:
    """The output over one source file. ``pieces`` cover it up to ``tail`` (None: all of
    it); from there (an M4A whose ``moov`` comes last) it is made of the source's own tail,
    once that came (``ending``). ``space``: its tag space. ``total`` None: the source's
    size is not known, nor the output's then - its last piece runs to the source's end."""

    kind: str  # "mp3", "flac", "m4a", "opus" or "ogg": as Navidrome names a file of it
    recipe: Recipe
    source_total: int | None
    total: int | None
    pieces: tuple[Piece, ...]
    space: tuple[int, int]
    digest: str  # of everything the output depends on beside the source's own bytes
    tail: int | None = None
    room: int = 0  # how much longer than the source's the tail is
    # An MP3's ID3v1 tag of the placeholder's tags: in place of the source's own, when it
    # has one (a source of a size not known: found at its end).
    trailer: bytes | None = None
    _head: bytes = field(default=b"", repr=False)  # (the boxes before the audio)
    _ending: bytes | None = field(default=None, repr=False)
    # Whether the whole output carries the tags: None while a tail is not made yet, False
    # when it took none (its ``moov`` could not be written: the source's own tail then,
    # as long as stated). The keep is told (``outcome``).
    tagged: bool | None = True
    outcome: Outcome = field(default_factory=Outcome, repr=False)
    # A digest of the source's bytes the plan was made from, each with its offset
    # (``planning``): two links whose files have the same size, the same strong ETag and
    # the same first bytes so are one file, as far as can be shown.
    head: str = field(default="", repr=False)
    # For the checks of the source's own audio (``delivery/length.py``), when its first
    # bytes are not at hand as the add-on sent them (a large tag of its own was passed
    # over): bytes those checks read as a file's first ones, and the size to read them
    # against (None: not known).
    facts: tuple[bytes, int | None] | None = field(default=None, repr=False)
    # Where the source's first audio byte is, when that is not where the output's first
    # source piece starts (zeros before an MP3's first frame, boxes between an MP4's
    # index and its audio): what tells one file from another is read from there.
    first_audio: int | None = field(default=None, repr=False)
    # A FLAC file's padding after its tags, as chosen (``planning``'s ``padding``): what a
    # play keeps across a renewed link (``formed.Final.padding``). None: other formats.
    padding: int | None = None

    def __post_init__(self) -> None:
        if self.tagged:
            self.outcome.prepared = self.prepared

    @property
    def prepared(self) -> Prepared | None:
        """What the keep is told of the whole output; None while it is not known to carry
        the tags."""
        if self.tagged is not True:
            return None
        return Prepared(self.kind, self.recipe.tags, self.space)

    @property
    def held(self) -> int:
        """The bytes the plan holds in memory - with those of a tail it may yet make."""
        own = sum(len(piece.data) for piece in self.pieces if piece.data is not None)
        own += len(self._head) + len(self.trailer or b"")
        if self.tail is not None and self.source_total is not None:
            own += self.source_total - self.tail + self.room
        return own

    def ending(self, tail: bytes | None = None) -> bytes | None:
        """The output from ``tail`` on, made of the source's bytes from there (``tail``;
        None: only when made already). The same source bytes give the same ending."""
        if self._ending is None and tail is not None and self.tail is not None:
            made = _rear_tail(self._head, self.tail, tail, self.recipe, self.room)
            self.tagged = made is not None
            self.outcome.prepared = self.prepared
            if made is None:  # no tags could be written: the source's own, as long
                made = tail + struct.pack(">I4s", self.room, b"free") + bytes(self.room - 8)
            self._ending = made
        return self._ending

    def spans(self, first: int, last: int) -> list[Piece]:
        """The pieces of the output's bytes ``first`` to ``last`` (of an output whose size
        is known), cut to them; its tail, as far as they reach into it, is one piece
        without data from the source's tail on (``source`` = ``tail``, to the source's
        end)."""
        found: list[Piece] = []
        for piece in self.pieces:
            assert piece.size is not None
            begin, end = max(piece.at, first), min(piece.at + piece.size, last + 1)
            if begin >= end:
                continue
            skip = begin - piece.at
            if piece.data is not None:
                found.append(Piece(begin, end - begin, piece.data[skip : skip + end - begin]))
            elif piece.swap is not None:
                found.append(Piece(begin, end - begin, None, piece.source, piece.swap, skip))
            else:
                found.append(Piece(begin, end - begin, None, piece.source + skip))
        if self.tail is not None and last >= self.tail:
            begin = max(self.tail, first)
            found.append(Piece(begin, last + 1 - begin, None, self.tail))
        return found


def trailed(source: bytes, swap: bytes) -> bytes:
    """An MP3 file's last 128 bytes as the output has them: ``swap`` when they are an
    ID3v1 tag, else as they are."""
    return swap if len(source) == TRAILER and source[:3] == b"TAG" else source


def run[T](
    steps: Generator[Need, bytes, T],
    read: Callable[[int, int], bytes],
    silent: int | None = None,
) -> T:
    """``steps`` (a plan being made) to its end, its spans read by ``read(offset, size)``;
    ``silent``: the silent placeholder's size, when it asks."""
    try:
        need = next(steps)
        while True:
            if need == SILENT:
                need = steps.send(b"" if silent is None else silent.to_bytes(8, "big"))
            elif need[0] == SKIPPED:
                need = steps.send(b"")
            else:
                need = steps.send(read(*need))
    except StopIteration as done:
        result: T = done.value
        return result


def sized(plan: Plan, total: int) -> Plan:
    """A plan made for a source whose size was not told, now that an answer told it
    (``total``): the same output - what was decided without the size stays decided, so
    that what was sent of the file before joins what is sent now."""
    assert plan.total is None and plan.pieces[-1].size is None
    *before, last = plan.pieces
    left = total - last.source
    if left <= 0:
        raise Unplanned("it ends within its first part")
    trailer = plan.trailer if left > TRAILER else None
    if trailer is not None:
        pieces: tuple[Piece, ...] = (
            *before,
            Piece(last.at, left - TRAILER, None, last.source),
            Piece(last.at + left - TRAILER, TRAILER, None, total - TRAILER, trailer),
        )
    else:
        pieces = (*before, Piece(last.at, left, None, last.source))
    facts = plan.facts
    if facts is not None and facts[1] is None and plan.kind == "mp3":
        facts = (facts[0], left)
    return Plan(
        plan.kind, plan.recipe, total, last.at + left, pieces, plan.space, plan.digest,
        trailer=trailer, head=plan.head, facts=facts, first_audio=plan.first_audio,
        padding=plan.padding,
    )  # fmt: skip


def whole(plan: Plan, source: bytes) -> bytes:
    """The whole output of ``plan`` over ``source`` (tests, and small files)."""
    out = bytearray()
    for piece in plan.pieces:
        if piece.data is not None:
            out += piece.data
        elif piece.swap is not None:
            out += trailed(source[piece.source : piece.source + TRAILER], piece.swap)
        elif piece.size is None:
            rest = source[piece.source :]
            if plan.trailer is not None and len(rest) >= TRAILER:
                rest = rest[:-TRAILER] + trailed(rest[-TRAILER:], plan.trailer)
            out += rest
        else:
            out += source[piece.source : piece.source + piece.size]
    if plan.tail is not None:
        out += plan.ending(source[plan.tail :]) or b""
    return bytes(out)


def planning(
    total: int | None, recipe: Recipe, padding: int | None = None
) -> Generator[Need, bytes, Plan]:
    """The plan for a source of ``total`` bytes (None: not told): asks for the spans it
    needs, each (offset, size), and is sent their bytes (fewer only at the source's end);
    a FLAC file's asks for the silent placeholder's size too (``SILENT``), unless
    ``padding`` says what its padding is (a play that goes on: the one it began with).
    Raises ``Unplanned``. The plan says what it was made from (``Plan.head``): a digest of
    every span it was sent, each with its offset - whatever drove it."""
    steps = _planning(total, recipe, padding)
    read = hashlib.sha256()
    try:
        need = next(steps)
        while True:
            data = yield need
            if need != SILENT and need[0] != SKIPPED:
                read.update(need[0].to_bytes(8, "big") + len(data).to_bytes(8, "big") + data)
            need = steps.send(data)
    except StopIteration as done:
        plan: Plan = done.value
    plan.head = read.hexdigest()
    return plan


def _planning(
    total: int | None, recipe: Recipe, padding: int | None
) -> Generator[Need, bytes, Plan]:
    head = yield (0, SNIFF if total is None else min(SNIFF, total))
    try:
        if head[:4] == b"fLaC":
            plan = yield from _flac(head, total, recipe, padding)
        elif head[4:8] == b"ftyp":
            plan = yield from _mp4(total, recipe)
        elif head[:4] == b"OggS":
            plan = yield from _ogg(total, recipe)
        elif head[:3] == b"ID3" or _frame(head, 0) is not None:
            plan = yield from _mp3(head, total, recipe)
        else:
            raise Unplanned("another format")
    except Unplanned:
        raise
    except Exception as exc:  # a file Mutagen cannot write, a layout cut short
        raise Unplanned(f"its tags cannot be written ({type(exc).__name__})") from None
    # The audio's first bytes, read with every plan (they are the answer's next ones, or a
    # plan's last read lies just before them): what was read for a plan tells its file
    # from another of the same size and strong ETag - its layout and the start of its
    # audio (``Plan.head``, made of all a plan read by what drives it).
    at = audio_start(plan)
    left = EVIDENCE if total is None else min(EVIDENCE, total - at)
    if left > 0:
        yield (at, left)
    return plan


def audio_start(plan: Plan) -> int:
    """Where the source's first audio byte is, as the plan found it."""
    if plan.first_audio is not None:
        return plan.first_audio
    if plan.tail is not None:
        return len(plan._head)  # (after its audio box's own header)
    return next(piece.source for piece in plan.pieces if piece.data is None)


def _exactly(offset: int, size: int) -> Generator[Need, bytes, bytes]:
    if size > HEAD_LIMIT:
        raise Unplanned("its first part is too large")
    data = (yield (offset, size)) if size else b""
    if len(data) != size:
        raise Unplanned("it ends before its first part does")
    return data


def digest(*parts: object) -> str:
    """A digest of ``parts``, each told from the next."""
    return _digest(*parts)


def _digest(*parts: object) -> str:
    made = hashlib.sha256()
    for part in parts:
        data = part if isinstance(part, bytes) else str(part).encode()
        made.update(len(data).to_bytes(8, "big") + data)
    return made.hexdigest()


def _reserved(info: Any) -> int:
    return RESERVE


def _delivered(head: bytes, suffix: str, recipe: Recipe, padding: Any = _reserved) -> bytes:
    """``head`` (a file's first part, all that Mutagen needs of it) with the tags written
    as ``write_delivered`` writes them, and the padding stated."""
    held = io.BytesIO(head)
    name = Path(f"audio{suffix}")
    tagging.write_delivered(name, recipe.comments(), fileobj=held, padding=padding)
    return held.getvalue()


# --- MP3 -------------------------------------------------------------------------------


class _Tagged:
    """What ``tags._write_id3`` and ``tags._write_mp4`` need of a file, for tags alone."""

    def __init__(self, tags: Any) -> None:
        self.tags = tags

    def save(self, fileobj: Any, **options: Any) -> None:
        self.tags.save(fileobj, **options)


def _id3(recipe: Recipe) -> tuple[bytes, bytes]:
    """The placeholder's tags as an ID3v2.4 tag with the reserve, and as an ID3v1 tag
    (as Mutagen writes one beside them into a file that has one)."""
    held, tags = io.BytesIO(), ID3()
    tagging._write_id3(_Tagged(tags), recipe.comments(), held, padding=_reserved)
    return held.getvalue(), bytes(MakeID3v1(tags))


def _mp3(head: bytes, total: int | None, recipe: Recipe) -> Generator[Need, bytes, Plan]:
    old = 0
    if head[:3] == b"ID3":
        if len(head) < 10 or any(byte & 0x80 for byte in head[6:10]):
            raise Unplanned("an ID3 tag that tells no size")
        size = (head[6] << 21) | (head[7] << 14) | (head[8] << 7) | head[9]
        old = 10 + size + (10 if head[5] & 0x10 else 0)
        if total is not None and old >= total:
            raise Unplanned("a tag alone")
        yield (SKIPPED, old)
    # MPEG audio right after the tag (other formats have ID3 tags in front too): a frame,
    # and the next one where it says.
    left = None if total is None else total - old
    probe = yield (old, _MP3_PROBE if left is None else min(_MP3_PROBE, left))
    at = 0
    while at < len(probe) and probe[at] == 0:
        at += 1
    if at and at + 4 > len(probe):
        more = _ZEROS + _MP3_PROBE
        probe = yield (old, more if left is None else min(more, left))
        while at < len(probe) and probe[at] == 0:
            at += 1
    frame = _frame(probe, at)
    if frame is None:
        raise Unplanned("no MPEG audio after its tag")
    following = at + frame[5]
    if following + 4 <= len(probe) and _frame(probe, following) is None:
        raise Unplanned("no MPEG audio after its tag")
    tag, last = _id3(recipe)
    digest = _digest(VERSION, "mp3", old, tag, last)
    space = (0, len(tag))
    facts = (probe[at:], None if left is None else left - at)  # (its audio's first frames)
    first = old + at  # (its first frame, past any zeros)
    if left is None:  # (to its end, wherever that is: its last 128 bytes looked at there)
        pieces: tuple[Piece, ...] = (Piece(0, len(tag), tag), Piece(len(tag), None, None, old))
        return Plan(
            "mp3", recipe, None, None, pieces, space, digest, trailer=last, facts=facts,
            first_audio=first,
        )  # fmt: skip
    assert total is not None
    size = len(tag) + left
    if left <= TRAILER:  # (no room for audio and a tag at its end)
        pieces = (Piece(0, len(tag), tag), Piece(len(tag), left, None, old))
        return Plan(
            "mp3", recipe, total, size, pieces, space, digest, facts=facts, first_audio=first
        )
    pieces = (
        Piece(0, len(tag), tag),
        Piece(len(tag), left - TRAILER, None, old),
        Piece(size - TRAILER, TRAILER, None, total - TRAILER, last),
    )
    return Plan(
        "mp3", recipe, total, size, pieces, space, digest, trailer=last, facts=facts,
        first_audio=first,
    )  # fmt: skip


# --- FLAC ------------------------------------------------------------------------------

_FLAC_GOES = (1, 6)  # padding and pictures: not read
_FLAC_COMMENTS = 4


def _flac_blocks(
    total: int | None,
) -> Generator[Need, bytes, tuple[list[tuple[int, bytes]], int]]:
    """A FLAC file's metadata blocks that stay, each (type, data) - its comments block as
    its vendor text alone -, and where its audio starts."""
    blocks: list[tuple[int, bytes]] = []
    at, kept = 4, 0
    for _ in range(_BLOCKS):
        header = yield from _exactly(at, 4)
        kind, size = header[0] & 0x7F, int.from_bytes(header[1:4], "big")
        if not blocks and kind != 0:
            raise Unplanned("a FLAC file without its stream information first")
        if kind == _FLAC_COMMENTS:
            # (Its vendor text stays, as Mutagen keeps it; its comments go.)
            start = yield from _exactly(at + 4, min(size, 4 + 1024))
            vendor = int.from_bytes(start[:4], "little")
            text = start[4 : 4 + vendor] if 4 + vendor <= len(start) else b""
            blocks.append((kind, len(text).to_bytes(4, "little") + text + bytes(4)))
        elif kind not in _FLAC_GOES:
            kept += size
            if kept > HEAD_LIMIT:
                raise Unplanned("its metadata is too large")
            blocks.append((kind, (yield from _exactly(at + 4, size))))
        else:
            yield (SKIPPED, 4 + size)
        at += 4 + size
        if total is not None and at > total:
            raise Unplanned("it ends within its metadata")
        if header[0] & 0x80:
            return blocks, at
    raise Unplanned("too many metadata blocks")


def _flac(
    head: bytes, total: int | None, recipe: Recipe, padding: int | None = None
) -> Generator[Need, bytes, Plan]:
    blocks, audio = yield from _flac_blocks(total)
    stand_in = bytearray(b"fLaC")
    for index, (kind, data) in enumerate(blocks):
        last = 0x80 if index == len(blocks) - 1 else 0
        stand_in += bytes([last | kind]) + len(data).to_bytes(3, "big") + data
    chosen = RESERVE if padding is None else padding
    header = _delivered(bytes(stand_in), ".flac", recipe, lambda info: chosen)
    if total is None:
        pieces: tuple[Piece, ...] = (
            Piece(0, len(header), header),
            Piece(len(header), None, None, audio),
        )
        digest = _digest(VERSION, "flac", audio, header)
        return Plan("flac", recipe, None, None, pieces, (0, len(header)), digest, padding=chosen)
    if padding is None:  # (chosen here: never the silent placeholder's size)
        told = yield SILENT
        if len(told) == 8 and len(header) + total - audio == int.from_bytes(told, "big"):
            chosen = RESERVE + 1
            header = _delivered(bytes(stand_in), ".flac", recipe, lambda info: chosen)
    pieces = (Piece(0, len(header), header), Piece(len(header), total - audio, None, audio))
    digest = _digest(VERSION, "flac", audio, header)
    size = len(header) + total - audio
    return Plan("flac", recipe, total, size, pieces, (0, len(header)), digest, padding=chosen)


# --- MP4 -------------------------------------------------------------------------------

_FRAGMENTS = (b"moof", b"styp", b"sidx")


def _mp4_boxes(
    total: int | None,
) -> Generator[Need, bytes, tuple[int, int, bytes, int]]:
    """An MP4's boxes up to its ``moov`` or its audio, whichever comes first: (where that
    box starts, where it ends, its type, its header's size)."""
    at = 0
    for _ in range(_BLOCKS):
        header = yield (at, 16 if total is None else min(16, total - at))
        if len(header) < 8:
            raise Unplanned("an MP4 file cut short")
        size, kind, start = int.from_bytes(header[:4], "big"), header[4:8], 8
        if size == 1:
            if len(header) < 16:
                raise Unplanned("an MP4 file cut short")
            size, start = int.from_bytes(header[8:16], "big"), 16
        elif size == 0:
            if total is None:
                raise Unplanned("an MP4 box to the end of a file whose size is not told")
            size = total - at
        if size < start or (total is not None and at + size > total):
            raise Unplanned("an MP4 box that does not fit its file")
        if kind in _FRAGMENTS:
            raise Unplanned("a fragmented MP4")
        if kind in (b"moov", b"mdat"):
            return at, at + size, kind, start
        at += size
        if total is not None and at >= total:
            break
    raise Unplanned("an MP4 file without audio")


def _mp4_header(at: int, end: int) -> Generator[Need, bytes, tuple[int, bytes, int]]:
    """An MP4 box's header at ``at``, in a box (or file) that ends at ``end``: its size,
    its type and its header's size."""
    box = yield (at, min(16, end - at))
    if len(box) < 8:
        raise Unplanned("an MP4 file cut short")
    size, kind, own = int.from_bytes(box[:4], "big"), box[4:8], 8
    if size == 1:
        if len(box) < 16:
            raise Unplanned("an MP4 file cut short")
        size, own = int.from_bytes(box[8:16], "big"), 16
    elif size == 0:
        size = end - at
    if size < own or at + size > end:
        raise Unplanned("an MP4 box that does not fit where it is")
    return size, kind, own


def _resized(header: bytes, size: int) -> bytes:
    """A box's header (8 or 16 bytes) with another size."""
    if len(header) == 8:
        if size >= 2**32:
            raise Unplanned("a box too large for its header")
        return size.to_bytes(4, "big") + header[4:]
    return header[:8] + size.to_bytes(8, "big")


def _mp4_index(start: int, end: int, header: int) -> Generator[Need, bytes, bytes]:
    """An MP4's first part up to the end of its ``moov`` (``start`` to ``end``, its own
    header ``header`` bytes), as the tags are written into it: without the tag container
    its ``udta`` holds (``meta`` - the file's own tags and cover, which the placeholder's
    replace), every other box of the ``moov`` and of its ``udta`` (chapters, say) as it
    is; a ``moov`` without a ``udta`` gets an empty one, last. The sizes of the ``udta``
    and the ``moov``, and the chunk offsets of its tracks, are moved by what was taken
    out or added. A ``meta`` is not read (told as passed over: ``SKIPPED``): the boxes
    are read one by one, and one that follows it by a read past it."""
    parts = [(yield from _exactly(0, start + header))]
    cuts: list[tuple[int, int]] = []
    at, kept, seen = start + header, start + header, False
    for _ in range(_BLOCKS):
        if at >= end:
            break
        size, kind, own = yield from _mp4_header(at, end)
        if kind == b"udta" and not seen:
            seen = True
            inner: list[bytes] = []
            within = at + own
            for _ in range(_BLOCKS):
                if within >= at + size:
                    break
                length, sort, _ = yield from _mp4_header(within, at + size)
                if sort == b"meta":
                    cuts.append((within, within + length))
                    yield (SKIPPED, length)
                else:
                    kept += length
                    if kept > HEAD_LIMIT:
                        raise Unplanned("its first part is too large")
                    inner.append((yield from _exactly(within, length)))
                within += length
            else:
                raise Unplanned("too many boxes in its user data")
            own_header = yield from _exactly(at, own)
            taken = sum(b - a for a, b in cuts if at <= a < at + size)
            parts.append(_resized(own_header, size - taken) + b"".join(inner))
        else:
            kept += size
            if kept > HEAD_LIMIT:
                raise Unplanned("its first part is too large")
            parts.append((yield from _exactly(at, size)))
        at += size
    else:
        raise Unplanned("too many boxes in its index")
    added = b"" if seen else struct.pack(">I4s", 8, b"udta")
    taken = sum(b - a for a, b in cuts)
    first = bytearray(parts[0])
    first[start : start + header] = _resized(
        bytes(first[start : start + header]), end - start - taken + len(added)
    )
    made = bytearray(first)
    for part in parts[1:]:
        made += part
    made += added

    def moved(offset: int) -> int:
        """A chunk's offset in the file with what was taken out of its index, and added."""
        if any(a <= offset < b for a, b in cuts):
            raise Unplanned("audio inside its tags")
        offset -= sum(b - a for a, b in cuts if b <= offset)
        return offset + len(added) if offset >= end - taken else offset

    _move_chunks(made, bytes(made), start + header, len(made), moved)
    return bytes(made)


def _first_chunk(moov: bytes, start: int, end: int) -> int | None:
    """The first chunk offset of the sound track (else of any track) in a ``moov``'s boxes
    between ``start`` and ``end``, as the file has them; None: no track says one."""
    found: dict[bool, list[int]] = {True: [], False: []}
    for kind, payload, stop in _boxes(moov, start, end):
        if kind != b"trak":
            continue
        sound = b"hdlr" in moov[payload:stop] and _handler(moov, payload, stop) == b"soun"
        offsets = _chunks(moov, payload, stop)
        found[sound] += offsets[:1]
    chosen = found[True] or found[False]
    return min(chosen) if chosen else None


def _handler(data: bytes, start: int, end: int) -> bytes | None:
    """The handler type of the track whose boxes lie between ``start`` and ``end``."""
    for kind, payload, stop in _boxes(data, start, end):
        if kind == b"mdia":
            for inner, at, last in _boxes(data, payload, stop):
                if inner == b"hdlr" and at + 12 <= last:
                    return data[at + 8 : at + 12]
    return None


def _chunks(data: bytes, start: int, end: int) -> list[int]:
    """The chunk offsets of the track whose boxes lie between ``start`` and ``end``."""
    for kind, payload, stop in _boxes(data, start, end):
        if kind in _MP4_INSIDE:
            found = _chunks(data, payload, stop)
            if found:
                return found
        elif kind in (b"stco", b"co64") and payload + 8 <= stop:
            width = 4 if kind == b"stco" else 8
            count = int.from_bytes(data[payload + 4 : payload + 8], "big")
            first = payload + 8
            values = [
                int.from_bytes(data[first + i * width : first + (i + 1) * width], "big")
                for i in range(min(count, (stop - first) // width))
            ]
            return sorted(values)[:1]
    return []


def _audio_box(end: int, total: int | None, chunk: int) -> Generator[Need, bytes, None]:
    """Where an MP4's first chunk is (``chunk``) checked against its ``mdat``: the first
    one after its ``moov`` (which ends at ``end``) must hold it."""
    at = end
    for _ in range(_BLOCKS):
        if total is not None and at >= total:
            break
        size, kind, own = yield from _mp4_header(at, total if total is not None else 2**62)
        if kind == b"mdat":
            if not at + own <= chunk < at + size:
                raise Unplanned("its index says its audio is elsewhere than its media")
            return
        if kind in _FRAGMENTS or kind == b"moov":
            break
        at += size
    raise Unplanned("no media after its index")


_MP4_INSIDE = (b"trak", b"mdia", b"minf", b"stbl")  # the boxes a track's chunk offsets are in


def _move_chunks(
    data: bytearray, boxes: bytes, start: int, end: int, moved: Callable[[int], int]
) -> None:
    """Every chunk offset of the tracks between ``start`` and ``end`` (the boxes inside a
    ``moov``) set in ``data`` to what ``moved`` makes of it. ``boxes``: ``data`` as it
    was, for its boxes (which stay where they are)."""
    for kind, payload, stop in _boxes(boxes, start, end):
        if stop > end:
            raise Unplanned("an MP4 box that does not fit its index")
        if kind in _MP4_INSIDE:
            _move_chunks(data, boxes, payload, stop, moved)
        elif kind in (b"stco", b"co64"):
            width = 4 if kind == b"stco" else 8
            if payload + 8 > stop:
                raise Unplanned("a chunk table cut short")
            count = int.from_bytes(data[payload + 4 : payload + 8], "big")
            if payload + 8 + count * width > stop:
                raise Unplanned("a chunk table cut short")
            for index in range(count):
                at = payload + 8 + index * width
                value = moved(int.from_bytes(data[at : at + width], "big"))
                if value >= 2 ** (8 * width):
                    raise Unplanned("a chunk offset that does not fit its table")
                data[at : at + width] = value.to_bytes(width, "big")


def _fragmented(moov: bytes) -> bool:
    """Whether a ``moov`` box (whole, with its header) says its file is in fragments."""
    start = 16 if moov[:4] == b"\x00\x00\x00\x01" else 8
    return any(kind == b"mvex" for kind, _, _ in _boxes(moov, start, len(moov)))


def _mp4(total: int | None, recipe: Recipe) -> Generator[Need, bytes, Plan]:
    start, end, kind, header = yield from _mp4_boxes(total)
    if kind == b"moov":
        head = yield from _mp4_index(start, end, header)
        if _fragmented(head[start:]):
            raise Unplanned("a fragmented MP4")
        # Its first audio byte: where its sound track's first chunk is, in the media
        # after its index - not the boxes between (what tells one file from another is
        # read from there; the output passes those boxes on as they are).
        listed = _first_chunk(head, start + header, len(head))  # (as the output has it)
        if listed is None:
            raise Unplanned("no chunks in its index")
        first = listed - (len(head) - end)  # (where it is in the source)
        yield from _audio_box(end, total, first)
        made = _delivered(head, ".m4a", recipe)
        if made[:start] != head[:start]:
            raise Unplanned("its first boxes changed")
        digest = _digest(VERSION, "m4a", end, made)
        space = (start, len(made))
        # (Its index as written tells the audio's length as the source's did.)
        if total is None:
            pieces: tuple[Piece, ...] = (
                Piece(0, len(made), made),
                Piece(len(made), None, None, end),
            )
            return Plan(
                "m4a", recipe, None, None, pieces, space, digest, facts=(made, None),
                first_audio=first,
            )  # fmt: skip
        pieces = (Piece(0, len(made), made), Piece(len(made), total - end, None, end))
        size = len(made) + total - end
        return Plan(
            "m4a", recipe, total, size, pieces, space, digest, facts=(made, size),
            first_audio=first,
        )  # fmt: skip
    # Its audio first: it passes as it is, and what follows it (its "moov") gets the tags
    # and exactly ``room`` bytes more, stated before any of it is read.
    if total is None:
        raise Unplanned("an MP4 file whose index comes last, and whose size is not told")
    if end == total or total - end > HEAD_LIMIT:
        raise Unplanned("an MP4 file whose index is not where it can be rewritten")
    head = yield from _exactly(0, start + header)  # (with the audio box's own header)
    room = _fresh_room(recipe)
    digest = _digest(VERSION, "m4a", "rear", mutagen.version_string, end, room, recipe.tags)
    return Plan(
        "m4a", recipe, total, total + room, (Piece(0, end, None, 0),), (end, total + room),
        digest, tail=end, room=room, _head=head, tagged=None,
    )  # fmt: skip


_STUB = struct.pack(">I4s4sI4s", 20, b"ftyp", b"M4A ", 0, b"M4A ") + struct.pack(">I4s", 8, b"moov")


def _fresh_room(recipe: Recipe) -> int:
    """How much a ``moov`` grows at most with the tags and the reserve: as one without any
    metadata does (one with some grows by less: its own goes)."""
    held = io.BytesIO(_STUB)
    tagging._write_mp4(_Tagged(MP4Tags()), recipe.comments(), held, padding=lambda info: 0)
    return len(held.getvalue()) - len(_STUB) + RESERVE


class _Hollow(io.RawIOBase):
    """A file of ``head``, then ``gap`` bytes that are not there, then ``tail``: an MP4
    with its audio left out, for Mutagen to write the tags into its ``moov`` at the
    offsets the whole file has (it reads and writes around the audio, never in it)."""

    def __init__(self, head: bytes, gap: int, tail: bytes) -> None:
        super().__init__()
        self._head, self._gap, self.tail = head, gap, bytearray(tail)
        self._at = 0

    @property
    def _start(self) -> int:
        return len(self._head) + self._gap

    def readable(self) -> bool:
        return True

    def writable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._at

    def seek(self, offset: int, whence: int = 0) -> int:
        base = (0, self._at, self._start + len(self.tail))[whence]
        if base + offset < 0:
            raise OSError("a seek before the file's start")
        self._at = base + offset
        return self._at

    def read(self, size: int | None = -1) -> bytes:
        end = self._start + len(self.tail)
        last = end if size is None or size < 0 else min(end, self._at + size)
        out = bytearray()
        while self._at < last:
            if self._at < len(self._head):
                part = self._head[self._at : min(last, len(self._head))]
            elif self._at < self._start:
                part = bytes(min(last, self._start) - self._at)
                if len(part) > HEAD_LIMIT:
                    raise OSError("a read of the audio left out")
            else:
                part = bytes(self.tail[self._at - self._start : last - self._start])
            out += part
            self._at += len(part)
        return bytes(out)

    def write(self, data: Any) -> int:
        data = bytes(data)
        if not data:
            return 0
        if self._at < self._start:
            raise OSError("a write before the file's last part")
        at = self._at - self._start
        if at > len(self.tail):
            self.tail += bytes(at - len(self.tail))
        self.tail[at : at + len(data)] = data
        self._at += len(data)
        return len(data)

    def truncate(self, size: int | None = None) -> int:
        size = self._at if size is None else size
        if size < self._start:
            raise OSError("a cut before the file's last part")
        length = size - self._start
        if length <= len(self.tail):
            del self.tail[length:]
        else:
            self.tail += bytes(length - len(self.tail))
        return size


def _rear_tail(head: bytes, at: int, tail: bytes, recipe: Recipe, room: int) -> bytes | None:
    """An MP4's last part (from ``at`` on: its ``moov``) with the tags written in, exactly
    ``room`` bytes longer; None when that cannot be done."""

    def written(padding: int) -> bytes:
        held = _Hollow(head, at - len(head), tail)
        tagging.write_delivered(
            Path("audio.m4a"), recipe.comments(), fileobj=held, padding=lambda info: padding
        )
        return bytes(held.tail)

    try:
        if not any(kind == b"moov" for kind, _, _ in _boxes(tail, 0, len(tail))):
            return None
        for kind, start, end in _boxes(tail, 0, len(tail)):
            if kind in _FRAGMENTS or (kind == b"moov" and _fragmented(tail[start - 8 : end])):
                return None
        least = len(written(0)) - len(tail)
        if least > room - 8:
            return None
        made = written(room - least)
    except Exception:  # (a "moov" Mutagen cannot write)
        return None
    return made if len(made) == len(tail) + room else None


# --- Ogg (Opus, Vorbis) ----------------------------------------------------------------


def _ogg_head(total: int | None) -> Generator[Need, bytes, tuple[list[bytes], str, int]]:
    """An Ogg Opus or Ogg Vorbis file's header pages (each as it is), its codec, and where
    its audio pages start."""
    pages: list[bytes] = []
    at, wanted, done, kind, serial = 0, 0, 0, "", b""
    while True:
        header = yield from _exactly(at, 27)
        if header[:4] != b"OggS" or header[4] != 0:
            raise Unplanned("not an Ogg page")
        lacing = yield from _exactly(at + 27, header[26])
        body = yield from _exactly(at + 27 + header[26], sum(lacing))
        if not pages:
            if not header[5] & 0x02 or header[5] & 0x01:
                raise Unplanned("an Ogg stream that does not begin here")
            if body[:8] == b"OpusHead":
                kind, wanted = "opus", 2
            elif body[:7] == b"\x01vorbis":
                kind, wanted = "ogg", 3
            else:
                raise Unplanned("another codec in Ogg")
            serial = header[14:18]
            if sum(1 for value in lacing if value < 255) != 1 or lacing[-1] == 255:
                raise Unplanned("its first page holds more than its first header")
        elif header[14:18] != serial:
            raise Unplanned("several streams in one Ogg file")
        pages.append(header + lacing + body)
        done += sum(1 for value in lacing if value < 255)
        at += 27 + header[26] + len(body)
        if done >= wanted:
            # (Its last header may share its page with the first audio: that page is
            # written anew with them, and the audio's pages start after it.)
            return pages, kind, at
        if at > HEAD_LIMIT or len(pages) > _BLOCKS:
            raise Unplanned("its header pages are too large")


def _segments(packets: list[bytes], *, open_end: bool = False) -> list[tuple[int, bytes, bool]]:
    """``packets`` as Ogg lacing has them: (packet, data, its packet ends here) each.
    ``open_end``: the last packet goes on on a later page (no segment ends it here)."""
    found: list[tuple[int, bytes, bool]] = []
    for index, packet in enumerate(packets):
        for start in range(0, len(packet) + 1, 255):
            data = packet[start : start + 255]
            found.append((index, data, len(data) < 255))
    if open_end and found:
        found.pop()  # (what would end it)
    return found


def _paged(
    packets: list[bytes],
    count: int,
    serial: int,
    *,
    vorbis: bool,
    after: list[tuple[int, bytes, bool]] | None = None,
    position: int = 0,
    last: bool = False,
) -> bytes | None:
    """``packets`` on exactly ``count`` Ogg pages, numbered from 1 (the pages after a
    stream's first): each page as full as it can be while every later one still gets a
    part. None when they do not fit so. A page no packet ends on tells no position (-1),
    as Ogg has it and Opus keeps it (RFC 7845, 4); a Vorbis header page's is zero whatever
    it holds (Vorbis I, A.2). ``after``: the segments of the audio that shared the last
    header page (``_segments``), which stay on the last page, after the headers - its
    position then the one that page had (``position``: of the audio that ends on it).
    ``last``: the last page there was ends the stream (a clip whose audio is all on that
    page), and so does the last one written."""
    segments = _segments(packets)
    extra = after or []
    least = count - 1 + (0 if extra else 1)
    if not least <= len(segments) <= 255 * count - len(extra) or len(extra) > 254:
        return None
    out = bytearray()
    at = 0
    for number in range(count):
        final = number == count - 1
        if final:
            mine = segments[at:]
            if len(mine) + len(extra) > 255:
                return None
            # (The audio's packets are other packets than the headers': told apart.)
            mine = mine + [(len(packets) + index, data, ends) for index, data, ends in extra]
        else:
            later = (count - 2 - number) + (0 if extra else 1)
            mine = segments[at : at + min(255, len(segments) - at - later)]
        page = OggPage()
        page.serial, page.sequence = serial, number + 1
        page.continued = at > 0 and not segments[at - 1][2]
        page.complete = mine[-1][2]
        page.last = final and last
        if final and extra:
            page.position = position
        else:
            page.position = 0 if vorbis or any(ends for _, _, ends in mine) else -1
        chunks: list[bytearray] = []
        previous: int | None = None
        for index, data, _ in mine:
            if index != previous:
                chunks.append(bytearray())
                previous = index
            chunks[-1] += data
        page.packets = [bytes(chunk) for chunk in chunks]
        out += page.write()
        at += len(mine)
    return bytes(out)


def _ogg(total: int | None, recipe: Recipe) -> Generator[Need, bytes, Plan]:
    pages, kind, audio = yield from _ogg_head(total)
    parsed = [OggPage(io.BytesIO(page)) for page in pages]
    every = OggPage.to_packets(parsed[1:])
    headers = 1 if kind == "opus" else 2  # (after the stream's first: on these pages)
    packets, shared = every[:headers], every[headers:]
    mark = b"OpusTags" if kind == "opus" else b"\x03vorbis"
    if len(packets) < headers or not packets[0].startswith(mark):
        raise Unplanned("no comments after its first header")
    old = VCommentDict(packets[0][len(mark) :], framing=kind != "opus")
    after = packets[0][len(mark) + old._size :]
    if kind == "opus" and after and after[0] & 0x01:
        raise Unplanned("data after its comments that is kept as it is")
    new = VCommentDict()
    new.vendor = old.vendor
    for key, values in recipe.comments().items():
        new[key] = list(values)
    comment = mark + new.write(framing=kind != "opus")
    count = len(parsed) - 1
    # Audio that shares the last header page (its first packets, the last of them perhaps
    # going on on the next page) stays on that page, as it is.
    extra = _segments(shared, open_end=not parsed[-1].complete) if shared else []
    # The comments are padded inside their packet (as Mutagen pads them) so that the header
    # keeps its page count and no later page is numbered anew: by the reserve; by more when
    # each page there was needs a part; by less when the pages there were hold no more.
    others = len(_segments(packets[1:])) + len(extra)
    most = 255 * (255 * count - others) - 1  # (the longest packet that leaves them room)
    padding = min(max(RESERVE, 255 * count - len(comment)), most - len(comment))
    if padding < 0:
        raise Unplanned("its tags do not fit its header pages")
    comment += bytes(padding)
    made = _paged(
        [comment, *packets[1:]], count, parsed[1].serial, vorbis=kind == "ogg",
        after=extra, position=parsed[-1].position, last=bool(parsed[-1].last),
    )  # fmt: skip
    if made is None:
        raise Unplanned("its tags do not fit its header pages")
    header = pages[0] + made
    digest = _digest(VERSION, kind, audio, header)
    space = (len(pages[0]), len(header))
    if total is None:
        pieces: tuple[Piece, ...] = (
            Piece(0, len(header), header),
            Piece(len(header), None, None, audio),
        )
        return Plan(kind, recipe, None, None, pieces, space, digest)
    pieces = (Piece(0, len(header), header), Piece(len(header), total - audio, None, audio))
    return Plan(kind, recipe, total, len(header) + total - audio, pieces, space, digest)


def added_bound(recipe: Recipe) -> int:
    """More bytes than any plan adds to a file with these tags: a byte of the output's
    audio lies in the source at most this far before its place in the output (what a plan
    takes out of the file - its own tags, covers, padding - only moves it further on). A
    request that starts in the middle of a file not planned yet asks for the source from
    this much earlier, beside the request for the file's first part."""
    comments = VCommentDict()
    for key, values in recipe.comments().items():
        comments[key] = list(values)
    vorbis = len(comments.write(framing=True)) + RESERVE + 2048  # (with any vendor text)
    return max(len(_id3(recipe)[0]), _fresh_room(recipe), vorbis) + 4096


# --- whole files -----------------------------------------------------------------------

_SUFFIXES = {".mp3": "mp3", ".flac": "flac", ".m4a": "m4a", ".opus": "opus", ".ogg": "ogg"}


def _space(kind: str, total: int) -> Generator[Need, bytes, tuple[int, int]]:
    """A file's tag space: where its tags and their padding are."""
    if kind == "mp3":
        head = yield from _exactly(0, 10)
        if head[:3] != b"ID3":
            raise Unplanned("no ID3 tag")
        size = (head[6] << 21) | (head[7] << 14) | (head[8] << 7) | head[9]
        return 0, 10 + size + (10 if head[5] & 0x10 else 0)
    if kind == "flac":
        _, audio = yield from _flac_blocks(total)
        return 0, audio
    if kind == "m4a":
        start, end, box, _ = yield from _mp4_boxes(total)
        if box == b"moov":
            return start, end
        return end, total
    pages, _, audio = yield from _ogg_head(total)
    return len(pages[0]), audio


def _read_at(path: Path) -> Callable[[int, int], bytes]:
    def read(offset: int, size: int) -> bytes:
        with path.open("rb") as source:
            source.seek(offset)
            return source.read(size)

    return read


_WHOLE = ("mp3", "flac", "m4a", "opus")  # (what a join copies out, Ogg Opus too)


def taggable(path: Path) -> bool:
    """Whether a whole file's format is one ``tagged_whole`` writes."""
    return _SUFFIXES.get(path.suffix.lower()) in _WHOLE


def tagged_whole(path: Path, recipe: Recipe, not_size: int | None = None) -> Prepared | None:
    """A whole audio file (a joined DASH or HLS song's, before anything is told of it)
    made the song's final file where it is: the tags written in with the reserve stated,
    as an answer's are. ``not_size``: the silent placeholder's size, which a FLAC file does
    not end up with. What the keep is told of it, or None: another format, or its tags
    could not be written (it may have been written to: not to be used)."""
    kind = _SUFFIXES.get(path.suffix.lower())
    if kind not in _WHOLE:
        return None
    try:
        tagging.write_delivered(path, recipe.comments(), not_size=not_size, padding=_reserved)
        space = run(_space(kind, path.stat().st_size), _read_at(path))
    except (Unplanned, OSError, mutagen.MutagenError, ValueError, struct.error):
        return None
    return Prepared(kind, recipe.tags, space)


def _within(info: Any) -> int:
    if info.padding < 0:
        raise _NoRoom
    return int(info.padding)


def _same_outside(one: Path, other: Path, space: tuple[int, int], *, id3v1: bool) -> bool:
    """Whether two files of one size are the same outside ``space`` - and, for an MP3,
    outside an ID3v1 tag at their end (128 bytes, which Mutagen writes with the tags)."""
    size = one.stat().st_size
    if size != other.stat().st_size:
        return False
    end = size
    with one.open("rb") as a, other.open("rb") as b:
        if id3v1 and size >= 128 + space[1]:
            a.seek(size - 128)
            if a.read(3) == b"TAG":
                end = size - 128
        for first, last in ((0, min(space[0], end)), (min(space[1], end), end)):
            a.seek(first)
            b.seek(first)
            left = last - first
            while left > 0:
                mine, theirs = a.read(min(left, 1 << 20)), b.read(min(left, 1 << 20))
                if mine != theirs or not mine:
                    return False
                left -= len(mine)
    return True


def settled(
    staged: Path,
    served: Path,
    prepared: Prepared,
    comments: Mapping[str, list[str]],
    not_size: int | None,
) -> str | None:
    """Whether ``staged`` - a copy of ``served``, a whole file in final form - is the
    song's library file with ``comments`` (its row's tags now), touched as little as can
    be: "as served" when they are the tags it was served with (not a byte changes), "in
    its tag space" when tags changed since were written there (its size and audio offsets
    stay). None: neither can be - its tags need more room, or it is a FLAC file of the
    silent placeholder's size (``not_size``) - and ``staged`` is ``served``'s copy again,
    to be tagged as before."""
    if not_size is not None and staged.stat().st_size == not_size:
        return None
    wanted = _comments(comments)
    # (Shown by the file itself: it carries the tags it was to be served with - an M4A
    # whose index took none has its own still, and is tagged as any delivery is.)
    marker = tagging.marker_of(staged)
    told = _comments(json.loads(prepared.tags))
    if marker is None or marker.silence or [marker.track] != told.get(tagging.MARKER_TRACK):
        return None
    if told == wanted:
        return "as served"
    try:
        tagging.write_delivered(staged, wanted, padding=_within)
        if _same_outside(staged, served, prepared.space, id3v1=prepared.kind == "mp3"):
            return "in its tag space"
    except (_NoRoom, OSError, mutagen.MutagenError, ValueError, struct.error):
        pass
    # (Whatever was written goes: the copy as it was served, for the usual tagging.)
    with served.open("rb") as source, staged.open("wb") as target:
        while chunk := source.read(1 << 20):
            target.write(chunk)
        target.flush()
        os.fsync(target.fileno())
    return None

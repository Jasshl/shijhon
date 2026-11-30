"""HLS playlists of add-ons' links, read without fetching anything.

An add-on's link may be an HLS playlist rather than a file: a list of segments that,
joined in order, are one audio stream (``delivery.dash`` fetches and joins them, as it
does a DASH manifest's, and ffmpeg copies the audio out of them). This module reads the
playlists (RFC 8216) in one pass over their lines, every count bounded as it is read, into
the addresses to fetch; every address resolves against the playlist's whole address after
its redirects, query included (RFC 3986).

A master playlist (``#EXT-X-STREAM-INF``) names the media playlists of its qualities: its
audio-only variants (``CODECS`` of audio alone, no ``RESOLUTION``), its audio renditions
(``#EXT-X-MEDIA:TYPE=AUDIO`` with a ``URI``), and variants that tell neither codecs nor a
resolution (perhaps audio). What a playlist does not tell stays unknown: a rendition's
codec is known when every variant that uses its group names its codecs and they name the
same one audio codec, its bandwidth when it is its group's only rendition and an
audio-only variant uses that group. Chosen, within the quality range asked for: of the
offers whose codec and rate are known, the one ``mpd.choose`` ranks highest (as for a DASH
manifest: lossless above every lossy bitrate, lossy ones by their bandwidth); when none of
those is in the range, a rendition whose rate is not told (a known codec first, a group's
default first); then a variant that tells no codecs, by its bandwidth. An offer of a codec
not told is held to the range's kind (lossless or not) once its audio is read.

A media playlist is played when it is a whole recording - it ends (``#EXT-X-ENDLIST``) -
of segments in fragmented MP4 after an initialization section (``#EXT-X-MAP``), MPEG-TS,
or packed audio (ADTS AAC, MP3, AC-3, E-AC-3, each segment with an ID3 tag of its
timestamp); whole files or byte ranges of one (``#EXT-X-BYTERANGE``); plain or encrypted
with AES-128 (each segment on its own, CBC with PKCS7 padding, by a key at an address of
its own or in a ``data:`` address, and an IV the playlist states or the segment's media
sequence number). An initialization section is encrypted when an AES-128 key is in force
where it is declared, with that key and the IV it must state.

Refused, with a short reason that names no address: a live playlist (no end), a playlist in
several parts (a discontinuity, or another initialization section, after its first
segment: parts joined by stream copy do not keep their timing), any protection other than
AES-128 (SAMPLE-AES, a key system's ``KEYFORMAT``: FairPlay and the others; a master
playlist's session key of that kind too), a gap, a delta playlist (skipped segments),
variables (``#EXT-X-DEFINE``), an encrypted initialization section without its IV, a
media sequence number out of the 64-bit range, a playlist that does not follow the grammar
(a segment without its duration, a malformed attribute list or duration, an attribute
named twice, a key without its method, a media sequence number after the segments, master
and media tags in one playlist), a playlist over 1 MiB, of more than 3,000 segments, 512
keys or 256 variants and renditions, a master playlist that leads to another one, and one
without audio of a codec Shijhon copies out (AAC, MP3, FLAC, ALAC, Opus, AC-3, E-AC-3).
Attribute lists are read forward, a character at a time: the work is linear in the
playlist's size.
"""

from __future__ import annotations

import base64
import binascii
import math
import re
from dataclasses import dataclass, field
from urllib.parse import unquote_to_bytes, urljoin

import httpx
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from shijhon.delivery import mpd
from shijhon.delivery.mpd import OutOfRange, Part, Unsupported

MAX_PLAYLIST_BYTES = mpd.MAX_MANIFEST_BYTES
MAX_SEGMENTS = mpd.MAX_SEGMENTS
MAX_KEYS = 512  # different keys in one playlist (rotated every few segments, at most)
MAX_OFFERS = 256  # a master playlist's variants and renditions
KEY_BYTES = 16
MAX_SEQUENCE = 2**64 - 1  # a media sequence number is an unsigned 64-bit integer
# Content types of an HLS playlist (RFC 8216 and the older ones still served).
CONTENT_TYPES = frozenset(
    {"application/vnd.apple.mpegurl", "application/x-mpegurl", "audio/mpegurl", "audio/x-mpegurl"}
)
_START = b"#EXTM3U"
_SAFE = re.compile(r"[^A-Za-z0-9._/+-]")  # what a codec may say in a reason
_HEX_IV = re.compile(r"0[xX]([0-9A-Fa-f]{1,32})")
_RANGE = re.compile(r"(\d{1,15})(?:@(\d{1,15}))?")
_DECIMAL = re.compile(r"\d{1,15}(?:\.\d{1,15})?")  # (bounded: no backtracking to speak of)
_NAME = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-")
# Tags of master playlists and of media playlists: one playlist with both is ambiguous.
# Tags of master playlists and of media playlists, by their whole names (RFC 8216 4.3.3,
# 4.3.4 and the media playlist and segment tags, low-latency ones too): one playlist with
# both is ambiguous. (Tags of either - version, independent segments, start, session keys -
# are neither.)
_MASTER_TAGS = frozenset(
    {"#EXT-X-STREAM-INF", "#EXT-X-MEDIA", "#EXT-X-I-FRAME-STREAM-INF", "#EXT-X-SESSION-DATA",
     "#EXT-X-CONTENT-STEERING"}
)  # fmt: skip
_MEDIA_TAGS = frozenset(
    {"#EXTINF", "#EXT-X-TARGETDURATION", "#EXT-X-MEDIA-SEQUENCE",
     "#EXT-X-DISCONTINUITY-SEQUENCE", "#EXT-X-ENDLIST", "#EXT-X-PLAYLIST-TYPE",
     "#EXT-X-I-FRAMES-ONLY", "#EXT-X-KEY", "#EXT-X-MAP", "#EXT-X-BYTERANGE",
     "#EXT-X-DISCONTINUITY", "#EXT-X-GAP", "#EXT-X-SKIP", "#EXT-X-PART", "#EXT-X-PART-INF",
     "#EXT-X-PRELOAD-HINT", "#EXT-X-SERVER-CONTROL", "#EXT-X-PROGRAM-DATE-TIME",
     "#EXT-X-DATERANGE", "#EXT-X-BITRATE", "#EXT-X-RENDITION-REPORT"}
)  # fmt: skip
# A master playlist's variant tag at a line's start (not in a comment's text).
_VARIANT = re.compile(rb"(?m)^[ \t]*#EXT-X-STREAM-INF:")
_BOM = b"\xef\xbb\xbf"
# Codecs of video and of other media than audio: a variant with one is no audio-only one.
_VIDEO = ("avc1", "avc3", "hvc1", "hev1", "dvh1", "dvhe", "dva1", "dvav", "vp08", "vp09",
          "av01", "mp4v", "stpp", "wvtt")  # fmt: skip
_SURROUND = {"ac-3": "ac3", "ec-3": "eac3"}


def listed(data: bytes) -> bool:
    """Whether ``data`` (a link's answer, or its first bytes) is an HLS playlist: it starts
    with ``#EXTM3U`` (after a byte order mark or blank space, at most)."""
    return verdict(data) is True


def verdict(head: bytes) -> bool | None:
    """Whether bytes an answer starts with are an HLS playlist's: True, False, or None
    while they could still be either (fewer than ``#EXTM3U``, or blank space alone)."""
    if len(head) < len(_BOM) and _BOM.startswith(head):
        return None  # (a byte order mark, cut short so far)
    rest = head[:64].removeprefix(_BOM).lstrip()
    if rest.startswith(_START):
        return True
    if not rest:  # (nothing but a byte order mark, or blank space, so far)
        return None if len(head) < 64 else False
    return None if _START.startswith(rest) else False


def codec_kind(codec: str) -> str | None:
    """What a codec as playlists name it is: "flac", "alac", "aac", "mp3", "opus", "ac3",
    "eac3", or None."""
    lower = codec.strip().lower()
    if lower == "opus":
        return "opus"
    return _SURROUND.get(lower) or mpd.codec_kind(codec.strip())


# --- master playlists ----------------------------------------------------------------------


@dataclass(frozen=True)
class Offer:
    """A media playlist a master playlist names: an audio-only variant, an audio
    rendition, or a variant that tells neither codecs nor a resolution."""

    url: str = field(repr=False)
    codec: str  # as the playlist names it ("mp4a.40.2", "fLaC"); "?" when not told
    kind: str | None  # what ``codec_kind`` makes of it (None: not told, or another codec)
    bandwidth: int | None  # bits a second (None: not told)
    told: bool = True  # its codec is told
    rendition: bool = False
    default: bool = False  # (a rendition its group plays by default)

    @property
    def known(self) -> bool:
        """Whether what decides its place in a quality range is told: its codec, and its
        rate unless it is lossless."""
        return self.kind is not None and (self.kind in mpd.LOSSLESS or self.bandwidth is not None)

    def shown(self) -> str:
        rate = "?" if self.bandwidth is None else f"{round(self.bandwidth / 1000)}"
        return f"{self.codec} {rate}k"


@dataclass(frozen=True)
class _Ranked:
    """An offer as ``mpd.choose`` ranks it (its rate known)."""

    offer: Offer
    codec: str
    kind: str | None
    bandwidth: int


@dataclass(frozen=True)
class Choice:
    """The media playlist chosen of a master playlist, and what it offered."""

    url: str = field(repr=False)
    offer: Offer
    offered: tuple[str, ...]  # e.g. "flac 823k", "mp4a.40.2 ?k" (for the log)


def chosen(data: bytes, url: str, quality: tuple[str, str]) -> Choice | None:
    """The media playlist to fetch, when ``data`` (read from ``url``, its address after
    redirects) is a master playlist; None when it is a media playlist. ``quality``: the
    range chosen from, two of ``mpd.QUALITIES``. Raises ``Unsupported`` (``OutOfRange``)."""
    if len(data) > MAX_PLAYLIST_BYTES or _VARIANT.search(data) is None:
        return None  # (a media playlist: read once, by ``plan``)
    lines = _lines(data)
    variants: list[tuple[dict[str, str], str]] = []
    renditions: list[dict[str, str]] = []
    pending: dict[str, str] | None = None
    for line in lines[1:]:
        if line.startswith("#EXT-X-STREAM-INF:"):
            pending = _attributes(line)
        elif line.startswith("#EXT-X-MEDIA:"):
            renditions.append(_attributes(line))
        elif line.startswith("#EXT-X-SESSION-KEY:"):
            _method(_attributes(line))  # (a key system's: the whole master is refused)
        elif line.startswith("#EXT-X-DEFINE"):
            raise Unsupported("variables (EXT-X-DEFINE)")
        elif _tag(line) in _MEDIA_TAGS:
            raise Unsupported("master and media tags in one playlist")
        elif line and not line.startswith("#"):
            if pending is None:
                raise Unsupported("master and media tags in one playlist")
            variants.append((pending, line))
            pending = None
        if len(variants) + len(renditions) > MAX_OFFERS:
            raise Unsupported(f"more than {MAX_OFFERS} variants and renditions")
    if not variants:
        return None  # (no variant after all: read as a media playlist)
    offers: list[Offer] = []
    audio_only: dict[str, int] = {}  # a group's bandwidth: its audio-only variant's
    groups: dict[str, set[str]] = {}  # a group's audio codecs, as its variants name them
    untold: set[str] = set()  # groups a variant uses without naming its codecs
    members: dict[str, int] = {}  # a group's renditions with an address
    for attributes in renditions:
        if attributes.get("TYPE", "").upper() == "AUDIO" and attributes.get("URI"):
            group = attributes.get("GROUP-ID", "")
            members[group] = members.get(group, 0) + 1
    for attributes, uri in variants:
        codecs = [c.strip() for c in attributes.get("CODECS", "").split(",") if c.strip()]
        audio = [c for c in codecs if not c.lower().startswith(_VIDEO)]
        video = "RESOLUTION" in attributes or len(audio) < len(codecs)
        bandwidth = _number(attributes.get("AVERAGE-BANDWIDTH") or attributes.get("BANDWIDTH"))
        uses = attributes.get("AUDIO")
        if uses is not None and not audio:
            untold.add(uses)  # (no evidence of the group's codec: none is inferred)
        if uses is not None and audio:
            groups.setdefault(uses, set()).update(audio)
            if not video and bandwidth is not None:
                audio_only[uses] = max(audio_only.get(uses, 0), bandwidth)
        if video:
            continue
        address = _address(url, uri)
        if audio:
            offers.append(_offer(address, audio[0], bandwidth))
        else:  # (no codecs, no resolution: perhaps audio)
            offers.append(Offer(address, "?", None, bandwidth, told=False))
    for attributes in renditions:
        if attributes.get("TYPE", "").upper() != "AUDIO" or not attributes.get("URI"):
            continue
        group = attributes.get("GROUP-ID", "")
        named = groups.get(group, set())
        # (A mixed group, or one a variant uses without naming codecs: not told.)
        codec = next(iter(named)) if len(named) == 1 and group not in untold else ""
        address = _address(url, attributes["URI"])
        default = attributes.get("DEFAULT", "").upper() == "YES"
        # (An audio-only variant's rate is its group's: one rendition's only when alone.)
        rate = audio_only.get(group) if members.get(group) == 1 else None
        made = _offer(address, codec, rate)
        offers.append(
            Offer(made.url, made.codec, made.kind, made.bandwidth, made.told, True, default)
        )
    unique: list[Offer] = []
    seen: set[str] = set()
    for offer in offers:  # (an address named twice: as it was named first)
        if offer.url not in seen:
            seen.add(offer.url)
            unique.append(offer)
    if not unique:
        raise Unsupported("no audio-only variant or audio rendition")
    playable = [o for o in unique if o.kind is not None or not o.told]
    if not playable:
        names = ", ".join(sorted({o.codec for o in unique}))
        raise Unsupported(f"no AAC, MP3, FLAC, ALAC, Opus, AC-3 or E-AC-3 audio ({names[:80]})")
    offered = tuple(o.shown() for o in unique)
    best = _best(playable, quality)
    if best is None:
        raise OutOfRange(
            f"no quality in the chosen range ({quality[0]} to {quality[1]};"
            f" {', '.join(offered)[:80]})"
        )
    if best.url == url:
        raise Unsupported("a variant without an address of its own")
    return Choice(best.url, best, offered)


def _best(offers: list[Offer], quality: tuple[str, str]) -> Offer | None:
    """The offer to play within ``quality``: the best of those whose place in it is known;
    else a rendition of a rate not told; else a variant that tells no codecs."""
    known = [_Ranked(o, o.codec, o.kind, o.bandwidth or 0) for o in offers if o.known]
    try:
        return mpd.choose(known, *quality).offer
    except OutOfRange:
        pass
    low = quality[0]
    unrated = [
        o
        for o in offers
        if o.rendition
        and not o.known
        and (o.kind is None or (o.kind not in mpd.LOSSLESS and low != "lossless"))
    ]
    if unrated:  # (a known codec first, then the group's default)
        return min(unrated, key=lambda o: (o.kind is None, not o.default))
    guessed = [o for o in offers if not o.told and not o.rendition and o.bandwidth is not None]
    if guessed and low == "lossless":  # (its audio, once read, tells: ``held_to``)
        return max(guessed, key=lambda o: o.bandwidth or 0)
    ranked = [_Ranked(o, "?", "?", o.bandwidth or 0) for o in guessed]
    try:
        return mpd.choose(ranked, *quality).offer if ranked else None
    except OutOfRange:
        return None


def _offer(url: str, codec: str, bandwidth: int | None) -> Offer:
    shown = _SAFE.sub("", codec)[:32]
    if not shown:
        return Offer(url, "?", None, bandwidth, told=False)
    return Offer(url, shown, codec_kind(codec), bandwidth)


# --- media playlists -----------------------------------------------------------------------


@dataclass(frozen=True)
class Key:
    """An AES-128 key: where it is (an http(s) or ``data:`` address), and the IV the
    playlist states (None: each segment's media sequence number)."""

    url: str = field(repr=False)
    iv: bytes | None = None


@dataclass(frozen=True)
class Segment:
    part: Part
    key: Key | None  # None: not encrypted
    sequence: int  # its media sequence number (the IV when the key states none)


@dataclass(frozen=True)
class Plan:
    """What to fetch of a media playlist."""

    init: Part | None  # its initialization section (fragmented MP4, or MPEG-TS tables)
    init_key: Key | None  # the key in force where that was declared (with its IV)
    segments: tuple[Segment, ...]
    seconds: float  # its segments' durations added up
    ranges: bool  # its segments are byte ranges

    @property
    def layout(self) -> str:
        """What it is, for the log: "fMP4" (or "with a map"), "TS or packed audio", and
        "byte ranges", "AES-128"."""
        shape = "with a map" if self.init is not None else "TS or packed audio"
        if self.ranges:
            shape += ", byte ranges"
        if any(s.key is not None for s in self.segments):
            shape += ", AES-128"
        return shape


def plan(data: bytes, url: str) -> Plan:
    """The segments to fetch of the media playlist ``data``, read from ``url`` (its
    address after redirects), in one pass over its lines. Raises ``Unsupported``."""
    lines = _lines(data)
    sequence = 0
    ended = False
    key: Key | None = None  # the key in force
    keys: set[str] = set()
    init: tuple[Part, Key | None] | None = None  # the initialization section in force
    first_init: tuple[Part, Key | None] | None = None  # (the segments')
    segments: list[Segment] = []
    broken = False  # a discontinuity after a segment
    duration: float | None = None
    span: tuple[int, int | None] | None = None  # the next segment's byte range
    previous: tuple[str, int] | None = None  # the last byte range: its address and end
    seconds = 0.0
    ranges = False
    for line in lines[1:]:
        if not line:
            continue
        if line.startswith("#"):
            if not line.startswith("#EXT"):
                continue  # (a comment)
            name, _, value = line.partition(":")
            if name in _MASTER_TAGS:
                raise Unsupported("master and media tags in one playlist")
            if name == "#EXT-X-MEDIA-SEQUENCE":
                if segments:
                    raise Unsupported("a media sequence number after the segments")
                sequence = _sequence(value)
            elif name in ("#EXT-X-KEY", "#EXT-X-SESSION-KEY"):
                attributes = _attributes(line)
                method = _method(attributes)
                if name == "#EXT-X-KEY":
                    key = None if method == "NONE" else _key(url, attributes)
                    if key is not None:
                        keys.add(key.url)
                        if len(keys) > MAX_KEYS:
                            raise Unsupported(f"more than {MAX_KEYS} keys")
            elif name == "#EXT-X-MAP":
                attributes = _attributes(line)
                if not attributes.get("URI"):
                    raise Unsupported("an initialization section without an address")
                address = _address(url, attributes["URI"])
                section = Part(address)
                if attributes.get("BYTERANGE"):
                    section = _ranged(address, attributes["BYTERANGE"], start=0)
                if key is not None and key.iv is None:  # (RFC 8216 4.3.2.5)
                    raise Unsupported("an encrypted initialization section without its IV")
                init = (section, key)
                if segments and init != first_init:
                    raise Unsupported(
                        "a playlist in several parts (another initialization section)"
                    )
            elif name == "#EXTINF":
                duration = _duration(value)
            elif name == "#EXT-X-BYTERANGE":
                span = _span(value)
            elif name == "#EXT-X-DISCONTINUITY":
                broken = bool(segments)  # (before the first segment: nothing to part)
            elif name == "#EXT-X-GAP":
                raise Unsupported("a playlist with a gap")
            elif name == "#EXT-X-SKIP":
                raise Unsupported("a delta playlist (skipped segments)")
            elif name == "#EXT-X-DEFINE":
                raise Unsupported("variables (EXT-X-DEFINE)")
            elif name == "#EXT-X-ENDLIST":
                ended = True
            continue
        # A segment's address.
        if broken:
            raise Unsupported("a playlist in several parts (a discontinuity)")
        if duration is None:
            raise Unsupported("a segment without its duration")
        if len(segments) >= MAX_SEGMENTS:
            raise Unsupported(f"more than {MAX_SEGMENTS:,} segments")
        number = sequence + len(segments)
        if number > MAX_SEQUENCE:
            raise Unsupported("a media sequence number out of range")
        if not segments:
            first_init = init
        address = _address(url, line)
        if address == url:
            raise Unsupported("a segment without an address of its own")
        part = Part(address)
        if span is not None:
            ranges = True
            part = _located(address, span, previous)
            assert part.last is not None
            previous = (address, part.last + 1)
        else:
            previous = None
        segments.append(Segment(part, key, number))
        seconds += duration
        if seconds > mpd.MAX_SECONDS:
            raise Unsupported("a duration that cannot be read")
        duration, span = None, None
    if not ended:
        raise Unsupported("a live playlist (it has no end)")
    if not segments:
        raise Unsupported("a playlist without segments")
    if first_init is None:
        return Plan(None, None, tuple(segments), seconds, ranges)
    return Plan(first_init[0], first_init[1], tuple(segments), seconds, ranges)


# --- segments ------------------------------------------------------------------------------


def decrypted(data: bytes, key: bytes, iv: bytes) -> bytes:
    """A segment encrypted with AES-128 (CBC, PKCS7 padding) as it was. Raises
    ``ValueError`` for bytes that are not such a segment of that key."""
    if not data or len(data) % 16:
        raise ValueError("not whole blocks")
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    plain = decryptor.update(data) + decryptor.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    return unpadder.update(plain) + unpadder.finalize()


def iv_of(key: Key, sequence: int) -> bytes:
    """A segment's IV: the key's, else its media sequence number (big-endian)."""
    return key.iv if key.iv is not None else sequence.to_bytes(16, "big")


def inline_key(url: str) -> bytes | None:
    """A key given in a ``data:`` address itself; None for another address. Raises
    ``Unsupported`` for one that is not 16 bytes."""
    if not url.lower().startswith("data:"):
        return None
    head, comma, payload = url[5:].partition(",")
    if not comma:
        raise Unsupported("a key address that cannot be read")
    try:
        value = (
            base64.b64decode(payload, validate=True)
            if head.lower().endswith(";base64")
            else unquote_to_bytes(payload)
        )
    except (binascii.Error, ValueError):
        raise Unsupported("a key address that cannot be read") from None
    if len(value) != KEY_BYTES:
        raise Unsupported("a key that is not 16 bytes")
    return value


def without_id3(segment: bytes) -> bytes:
    """A packed audio segment (ADTS AAC, MP3, AC-3) without the ID3 tag of its timestamp
    that starts it: the segments joined are one stream."""
    if len(segment) < 10 or segment[:3] != b"ID3":
        return segment
    size = 0
    for byte in segment[6:10]:
        if byte & 0x80:  # (not a synchsafe size: not a tag)
            return segment
        size = (size << 7) | byte
    end = 10 + size + (10 if segment[5] & 0x10 else 0)  # (and its footer, when it has one)
    return segment[end:] if end <= len(segment) else segment


def container(head: bytes) -> str | None:
    """What joined segments are, by their first bytes (an MP4's boxes, MPEG-TS packets, an
    ADTS, MPEG audio or AC-3 frame): ffmpeg's demuxer for them, or None."""
    if len(head) >= 8 and head[4:8] in (b"ftyp", b"styp", b"moov", b"moof", b"sidx", b"free"):
        return "mp4"
    if head[:1] == b"\x47" and (len(head) <= 188 or head[188:189] == b"\x47"):
        return "mpegts"
    if len(head) >= 6 and head[:2] == b"\x0b\x77":  # AC-3 sync: its bitstream ID tells which
        return "ac3" if head[5] >> 3 <= 10 else "eac3"
    if len(head) >= 2 and head[0] == 0xFF:
        if head[1] & 0xF6 == 0xF0:  # sync, layer 0: ADTS
            return "aac"
        if head[1] & 0xE0 == 0xE0 and head[1] & 0x06:  # sync, a layer: MPEG audio
            return "mp3"
    return None


# --- reading -------------------------------------------------------------------------------


def _lines(data: bytes) -> list[str]:
    if len(data) > MAX_PLAYLIST_BYTES:
        raise Unsupported("a playlist over 1 MiB")
    if not listed(data):
        raise Unsupported("not an HLS playlist")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise Unsupported("an unreadable playlist") from None
    lines = [line.strip() for line in text.lstrip().splitlines()]
    if not lines or lines[0] != "#EXTM3U":
        raise Unsupported("a playlist whose first line is not #EXTM3U alone")
    return lines


def _attributes(line: str) -> dict[str, str]:
    """A tag's attribute list (``NAME=value,NAME="quoted, value"``), its values unquoted:
    read forward, each character once - a malformed list is refused where it stops
    following the grammar (RFC 8216 4.2), and so is a name given twice."""
    _, _, text = line.partition(":")
    found: dict[str, str] = {}
    at, end = 0, len(text)
    while at < end:
        start = at
        while at < end and text[at] in _NAME:
            at += 1
        name = text[start:at]
        if not name or at >= end or text[at] != "=":
            raise Unsupported("an attribute list that cannot be read")
        at += 1
        if at < end and text[at] == '"':
            close = text.find('"', at + 1)
            if close < 0:
                raise Unsupported("an attribute list that cannot be read")
            value = text[at + 1 : close]
            at = close + 1
        else:
            stop = text.find(",", at)
            stop = end if stop < 0 else stop
            value = text[at:stop].strip()
            if '"' in value:
                raise Unsupported("an attribute list that cannot be read")
            at = stop
        if name in found:
            raise Unsupported("an attribute named twice")
        found[name] = value
        if at < end:
            if text[at] != ",":
                raise Unsupported("an attribute list that cannot be read")
            at += 1
            while at < end and text[at] == " ":  # (a space after a comma, as some write)
                at += 1
            if at >= end:
                raise Unsupported("an attribute list that cannot be read")
    return found


def _tag(line: str) -> str:
    """A tag line's whole tag name ("#EXT-X-KEY"); "" for another line."""
    return line.partition(":")[0] if line.startswith("#EXT") else ""


def _duration(value: str) -> float:
    """A segment's duration (``#EXTINF:<duration>,[<title>]``): a decimal number."""
    told = value.partition(",")[0].strip()
    if _DECIMAL.fullmatch(told) is None:
        raise Unsupported("a segment duration that cannot be read")
    duration = float(told)
    if not math.isfinite(duration):
        raise Unsupported("a segment duration that cannot be read")
    return duration


def _method(attributes: dict[str, str]) -> str:
    """A key's method: NONE or AES-128. Raises ``Unsupported`` for protection by a key
    system (DRM)."""
    if "METHOD" not in attributes:
        raise Unsupported("a key without its method")
    method = attributes["METHOD"].strip().upper()
    keyformat = attributes.get("KEYFORMAT", "identity").strip().lower()
    if method == "NONE":
        return method
    if method == "AES-128" and keyformat == "identity":
        return method
    shown = _SAFE.sub("", method)[:24]
    raise Unsupported(f"protected audio ({shown})")


def _key(url: str, attributes: dict[str, str]) -> Key:
    uri = attributes.get("URI", "")
    if not uri:
        raise Unsupported("an AES-128 key without an address")
    if "{$" in uri:  # (a variable's reference: never asked for, nor read, as it is)
        raise Unsupported("variables (EXT-X-DEFINE)")
    address = uri if uri.lower().startswith("data:") else urljoin(url, uri)
    if inline_key(address) is None:
        _check_address(address)
    iv = None
    if attributes.get("IV"):
        found = _HEX_IV.fullmatch(attributes["IV"].strip())
        if found is None:
            raise Unsupported("an IV that cannot be read")
        iv = bytes.fromhex(found[1].zfill(32))
    return Key(address, iv)


def _address(url: str, uri: str) -> str:
    """``uri`` resolved against the playlist's whole address (RFC 3986 5.2: a reference of
    a query alone keeps the playlist's path)."""
    if "{$" in uri:  # (a variable's reference: never fetched as it is)
        raise Unsupported("variables (EXT-X-DEFINE)")
    address = urljoin(url, uri.strip())
    _check_address(address)
    return address


def _sequence(value: str) -> int:
    try:
        number = int(value.strip())
    except ValueError:
        raise Unsupported("a media sequence number that cannot be read") from None
    if not 0 <= number <= MAX_SEQUENCE:
        raise Unsupported("a media sequence number out of range")
    return number


def _number(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        number = int(value.strip())
    except ValueError:
        return None
    return number if 0 < number < 2**63 else None


def _span(value: str) -> tuple[int, int | None]:
    found = _RANGE.fullmatch(value.strip())
    if found is None or int(found[1]) <= 0:
        raise Unsupported("a byte range that cannot be read")
    return int(found[1]), int(found[2]) if found[2] is not None else None


def _located(address: str, span: tuple[int, int | None], previous: tuple[str, int] | None) -> Part:
    """A segment's byte range: at its offset, or right after the previous segment's range
    of the same address."""
    length, first = span
    if first is None:
        if previous is None or previous[0] != address:
            raise Unsupported("a byte range without its offset")
        first = previous[1]
    return Part(address, first, first + length - 1)


def _ranged(address: str, value: str, start: int) -> Part:
    """An initialization section's byte range ("length[@offset]", from ``start`` without
    an offset)."""
    length, first = _span(value)
    begin = start if first is None else first
    return Part(address, begin, begin + length - 1)


def _check_address(url: str) -> None:
    try:
        parsed = httpx.URL(url)
    except (httpx.InvalidURL, ValueError, TypeError):
        raise Unsupported("an address that cannot be read") from None
    if parsed.scheme not in ("http", "https") or not parsed.host:
        raise Unsupported("an address that is not http(s)")

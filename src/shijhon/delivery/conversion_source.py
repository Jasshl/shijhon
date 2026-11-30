"""The source of a streamed conversion, read from its first bytes as Navidrome will read
the song's library file (TagLib 2.0.2, which Navidrome 0.64.2 uses).

A conversion streamed as the add-on's answer arrives must make Navidrome's own decision
(``delivery/converting.py``): whether it converts at all, and at which bitrate, sample
rate and channels. Those come from the library file Navidrome would have scanned after a
download, which is the song in final form (``delivery/finalform.py``): its audio is the
add-on's, byte for byte, behind the library's tags. So the first bytes of that answer,
with its size, tell them, as TagLib computes them:

- FLAC: sample rate, channels and length from STREAMINFO; the bitrate from the audio's
  bytes (the file's size past its last metadata block) over that length;
- MP3: from the first frame, and its Xing/Info or VBRI header when it has one (else the
  frame's own bitrate, the length from the size);
- M4A whose index comes first: the first sound track's length, channels and sample rate;
  an AAC track's bitrate from its ``esds``, an ALAC track's from its own box, else from the
  ``mdat`` boxes' sizes over the length (only once every one of them is told);
- PCM WAV: from its ``fmt`` and the size of its ``data``.

Where TagLib needs what only the whole file tells - an Ogg file's last page, a fragmented
MP4 that a delivery copies into one piece first, an Ogg FLAC copied into FLAC - the bitrate
is not known here (``kbps`` None): no estimate of it decides anything (its tags, container
and the length the catalog states are each off by their own amount). A decision that needs
it - a lossy source's own bitrate, a limit against it - goes download-first and Navidrome
makes it; one that does not (a lossless source converted to a format at the requested or
default bitrate) is converted as it streams. ffmpeg reads each of these from a pipe; an M4A
whose index follows its audio it does not (it silently writes nothing), so that one goes
download-first.
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass

from shijhon.delivery.length import audio_kind, audio_length, complete


class _More:
    """More of the file's first bytes are needed to tell."""


MORE = _More()


@dataclass(frozen=True)
class Source:
    """The source as Navidrome would read its library file: the suffix it has there
    ("flac", "mp3", "m4a", "opus", "ogg", "wav"), whether it is lossless, its bitrate in
    kbit/s (TagLib's; None: not known from the first bytes), sample rate and channels
    (0: not told), and its length in seconds when TagLib's is known exactly."""

    container: str
    lossless: bool
    kbps: int | None
    rate: int
    channels: int
    seconds: float | None = None

    def above(self, cap: int) -> bool | None:
        """Whether its bitrate is above ``cap``; None: not known (Navidrome decides)."""
        return None if self.kbps is None else self.kbps > cap


def navidrome_seconds(milliseconds: float) -> float:
    """A length as Navidrome keeps it: TagLib's milliseconds (an integer) as seconds in a
    float32, to the hundredth."""
    single = struct.unpack("f", struct.pack("f", int(milliseconds) / 1000))[0]
    rounded = math.floor(abs(single) * 100 + 0.5) / 100
    return float(struct.unpack("f", struct.pack("f", rounded))[0])


def _id3_size(head: bytes) -> int | None:
    """Where the audio begins after an ID3v2 tag (0: no tag); None: a tag cut short."""
    if head[:3] != b"ID3":
        return 0
    if len(head) < 10:
        return None
    size = 0
    for byte in head[6:10]:
        size = (size << 7) | (byte & 0x7F)
    return 10 + size + (10 if head[5] & 0x10 else 0)


def read(head: bytes, total: int | None, ended: bool) -> Source | str | _More:
    """The source from the first bytes ``head`` of a file of ``total`` bytes (None: not
    told), ``ended``: the file ends with them. ``MORE``: more bytes are needed; a text: why
    it is not converted as it streams."""
    start = _id3_size(head)
    if start is None:
        return MORE if not ended else "its first bytes are cut short"
    data = head[start:]
    if len(data) < 12 and not ended:
        return MORE
    found: Source | str | _More
    if data[:4] == b"fLaC":
        found = _flac(data, start, total)
    elif data[4:8] == b"ftyp":
        found = _mp4(data, total)
    elif data[:4] == b"OggS":
        found = _ogg(data)
    elif data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        found = _wav(data)
    else:
        found = _mp3(head, start, total)
    if found is MORE and ended:
        return "its first bytes do not tell its format"
    return found


def _flac(data: bytes, offset: int, total: int | None) -> Source | str | _More:
    if len(data) < 42:
        return MORE
    if data[4] & 0x7F != 0:
        return "its FLAC header is not readable"
    info = _streaminfo(data[8:42])
    if info is None:
        return "its FLAC header is not readable"
    rate, channels, samples = info
    at = 4
    while True:  # (every metadata block's header, to where the audio begins)
        if at + 4 > len(data):
            return MORE
        last = data[at] & 0x80
        at += 4 + int.from_bytes(data[at + 1 : at + 4], "big")
        if last:
            break
    length = samples * 1000.0 / rate if samples and rate else 0.0
    seconds = navidrome_seconds(int(length + 0.5)) if length else None
    kbps = None
    if total is not None and length:
        kbps = int((total - offset - at) * 8.0 / length + 0.5)
    return Source("flac", True, kbps, rate, channels, seconds)


def _streaminfo(block: bytes) -> tuple[int, int, int] | None:
    """STREAMINFO's sample rate, channels and samples (TagLib's reading)."""
    if len(block) < 18:
        return None
    flags = int.from_bytes(block[10:14], "big")
    rate, channels = flags >> 12, ((flags >> 9) & 7) + 1
    samples = ((flags & 0xF) << 32) | int.from_bytes(block[14:18], "big")
    return (rate, channels, samples) if rate else None


_MPEG_RATES = {1: (44100, 48000, 32000), 2: (22050, 24000, 16000), 25: (11025, 12000, 8000)}


def _mp3(head: bytes, start: int, total: int | None) -> Source | str | _More:
    if not complete(head):
        return MORE
    found = audio_kind(head, total, audio_length(head, total))
    if found is None or found[0] != "mp3" or found[1] is None:
        return "its format is not one converted as it streams"
    at = start
    while at < len(head) and head[at] == 0 and at - start <= 4096:
        at += 1
    version = {3: 1, 2: 2, 0: 25}.get((head[at + 1] >> 3) & 0x03)
    rate_index = (head[at + 2] >> 2) & 0x03
    if version is None or rate_index == 3:
        return "its first MP3 frame is not readable"
    rate = _MPEG_RATES[version][rate_index]
    channels = 1 if (head[at + 3] >> 6) & 0x03 == 3 else 2
    kbps = found[1]
    length = audio_length(head, total)  # (its Xing/Info or VBRI frame count)
    if length is not None:
        seconds: float | None = navidrome_seconds(int(length * 1000 + 0.5))
    elif total is not None and kbps:
        seconds = navidrome_seconds(int((total - at) * 8.0 / kbps + 0.5))
    else:
        seconds = None
    return Source("mp3", False, kbps, rate, channels, seconds)


def _wav(data: bytes) -> Source | str | _More:
    """A WAVE file's ``fmt`` and ``data`` (TagLib's ``RIFF::WAV::Properties``)."""
    at, fmt, size = 12, None, None
    while at + 8 <= len(data):
        kind, length = data[at : at + 4], int.from_bytes(data[at + 4 : at + 8], "little")
        if kind == b"fmt ":
            if at + 8 + 16 > len(data):
                return MORE
            fmt = data[at + 8 : at + 8 + length]
        elif kind == b"data":
            size = length + (length & 1)
            break
        at += 8 + length + (length & 1)
    if fmt is None or size is None:
        return MORE
    tag = int.from_bytes(fmt[0:2], "little")
    if tag == 0xFFFE and len(fmt) >= 26:
        tag = int.from_bytes(fmt[24:26], "little")
    if tag not in (1, 3):  # PCM, IEEE float
        return "its WAVE audio is not PCM"
    channels = int.from_bytes(fmt[2:4], "little")
    rate = int.from_bytes(fmt[4:8], "little")
    bits = int.from_bytes(fmt[14:16], "little")
    if not channels or not rate or size in (0, 0xFFFFFFFF, 0x100000000):
        return Source("wav", True, None, rate, channels)  # (a size not told: streamed)
    frames = size // (channels * ((bits + 7) // 8))
    millis = frames * 1000.0 / rate
    if not millis:
        return Source("wav", True, None, rate, channels)
    return Source(
        "wav",
        True,
        int(size * 8.0 / millis + 0.5),
        rate,
        channels,
        navidrome_seconds(int(millis + 0.5)),
    )


def _ogg(data: bytes) -> Source | str | _More:
    """An Ogg file's first packet: Opus, Vorbis or FLAC. TagLib reads the bitrate of Opus
    and Vorbis from the last page, so it is not known here; an Ogg FLAC goes into the
    library copied into FLAC, whose size is not this one's."""
    if len(data) < 27:
        return MORE
    count = data[26]
    if len(data) < 27 + count:
        return MORE
    size = sum(data[27 : 27 + count])
    packet = data[27 + count : 27 + count + size]
    if len(packet) < min(size, 51):
        return MORE
    if packet[:8] == b"OpusHead":
        return Source("opus", False, None, 48000, packet[9])
    if packet[:7] == b"\x01vorbis":
        return Source("ogg", False, None, int.from_bytes(packet[12:16], "little"), packet[11])
    if packet[:5] == b"\x7fFLAC" and packet[9:13] == b"fLaC":
        info = _streaminfo(packet[17:51])
        if info is None:
            return "its FLAC header is not readable"
        rate, channels, samples = info
        seconds = samples / rate if samples else None
        rounded = navidrome_seconds(int(seconds * 1000 + 0.5)) if seconds else None
        return Source("flac", True, None, rate, channels, rounded)
    return "its Ogg codec is not one converted as it streams"


def _boxes(data: bytes, start: int, end: int) -> list[tuple[bytes, int, int, int]]:
    """MP4 boxes (type, box start, payload start, box end) between ``start`` and ``end``,
    as far as their headers are in ``data``."""
    found = []
    at = start
    while at + 8 <= min(end, len(data)):
        size = int.from_bytes(data[at : at + 4], "big")
        kind = data[at + 4 : at + 8]
        header = 8
        if size == 1:
            if at + 16 > len(data):
                break
            size, header = int.from_bytes(data[at + 8 : at + 16], "big"), 16
        elif size == 0:
            size = 1 << 62  # to the file's end
        if size < header:
            break
        found.append((kind, at, at + header, at + size))
        at += size
    return found


def _child(data: bytes, box: tuple[int, int] | None, kind: bytes) -> tuple[int, int] | None:
    """A box's first child of ``kind`` (its payload start and end), within ``data``."""
    if box is None:
        return None
    for found, _, payload, end in _boxes(data, box[0], box[1]):
        if found == kind:
            return (payload, end) if end <= len(data) else None
    return None


def _mdat_total(
    data: bytes, top: list[tuple[bytes, int, int, int]], total: int | None
) -> int | None:
    """The size of every ``mdat`` box (TagLib counts them all), once the boxes seen reach
    the file's end; None: not told by these bytes."""
    if total is None or not top:
        return None
    if top[-1][3] != total and not (top[-1][3] >= 1 << 62):
        return None  # (boxes beyond the bytes read)
    if top[-1][3] >= 1 << 62:
        return None
    return sum(end - start for kind, start, _, end in top if kind == b"mdat")


def _mp4(data: bytes, total: int | None) -> Source | str | _More:
    """An MP4's audio as TagLib 2 reads it (``mp4properties.cpp``)."""
    top = _boxes(data, 0, len(data))
    moov = None
    for kind, _, payload, end in top:
        if kind in (b"mdat", b"moof") and moov is None:
            return "its index (moov) follows its audio"
        if kind == b"moov":
            if end > len(data):
                return MORE
            moov = (payload, end)
            break
    if moov is None:
        return MORE
    if moov[1] + 8 > len(data) and (total is None or moov[1] < total):
        return MORE  # (the box after it: where the audio begins, and its size)
    inner = _boxes(data, *moov)
    fragmented = any(kind == b"mvex" for kind, _, _, _ in inner)
    mvhd: tuple[int, int] | None = None
    track: tuple[int, int] | None = None
    for kind, _, payload, end in inner:
        if kind == b"mvhd" and payload + 20 <= len(data):
            mvhd = (
                int.from_bytes(data[payload + 12 : payload + 16], "big"),
                int.from_bytes(data[payload + 16 : payload + 20], "big"),
            )
        if kind == b"trak" and track is None:
            mdia = _child(data, (payload, end), b"mdia")
            hdlr = _child(data, mdia, b"hdlr") if mdia else None
            if hdlr is not None and data[hdlr[0] + 8 : hdlr[0] + 12] == b"soun":
                track = (payload, end)
    if track is None:
        return "it has no sound track"
    mdia = _child(data, track, b"mdia")
    mdhd = _child(data, mdia, b"mdhd") if mdia else None
    if mdhd is None:
        return "its track has no media header"
    box = data[mdhd[0] - 8 : mdhd[1]]  # (TagLib reads the box from its header)
    if box[8:9] == b"\x01":
        if len(box) < 44:
            return "its media header is short"
        unit, length = int.from_bytes(box[28:32], "big"), int.from_bytes(box[32:40], "big")
    else:
        if len(box) < 32:
            return "its media header is short"
        unit, length = int.from_bytes(box[20:24], "big"), int.from_bytes(box[24:28], "big")
    if length == 0 and mvhd is not None:
        unit, length = mvhd
    milliseconds = int(length * 1000.0 / unit + 0.5) if unit > 0 and length > 0 else 0
    minf = _child(data, mdia, b"minf") if mdia else None
    stbl = _child(data, minf, b"stbl") if minf else None
    stsd = _child(data, stbl, b"stsd") if stbl else None
    if stsd is None:
        return "its track has no sample description"
    entry = data[stsd[0] - 8 : stsd[1]]
    if fragmented:
        # A delivery copies it into one piece first: the library file's index is another
        # one, its bitrate not known here.
        lossless = entry[20:24] == b"alac"
        if entry[20:24] not in (b"mp4a", b"alac") or len(entry) < 50:
            return "its codec is not one converted as it streams"
        channels = (
            entry[73] if lossless and len(entry) > 73 else int.from_bytes(entry[40:42], "big")
        )
        rate = int.from_bytes(entry[84:88] if lossless else entry[46:50], "big")
        return Source("m4a", lossless, None, rate, channels)
    mdat = _mdat_total(data, top, total)
    seconds_known = navidrome_seconds(milliseconds) if milliseconds else None
    if entry[20:24] == b"mp4a" and len(entry) >= 50:
        channels = int.from_bytes(entry[40:42], "big")
        rate = int.from_bytes(entry[46:50], "big")
        kbps: int | None = 0
        if entry[56:60] == b"esds" and entry[64:65] == b"\x03":
            at = 65
            if entry[at : at + 3] == b"\x80\x80\x80":
                at += 3
            at += 4
            if entry[at : at + 1] == b"\x04":
                at += 1
                if entry[at : at + 3] == b"\x80\x80\x80":
                    at += 3
                at += 10
                if len(entry) < at + 4:
                    return "its AAC description is short"
                value = int.from_bytes(entry[at : at + 4], "big")
                if value != 0 or milliseconds <= 0:
                    kbps = int(value / 1000.0 + 0.5)
                elif mdat is not None:
                    kbps = int(mdat * 8 / milliseconds)
                else:
                    kbps = None  # (every mdat's size is not told by these bytes)
        return Source("m4a", False, kbps, rate, channels, seconds_known)
    if entry[20:24] == b"alac":
        if len(entry) != 88 or entry[56:60] != b"alac":
            return "its ALAC description is not readable"
        value = int.from_bytes(entry[80:84], "big")
        alac: int | None = int(value / 1000.0 + 0.5)
        if alac == 0 and milliseconds > 0:
            alac = int(mdat * 8 / milliseconds) if mdat is not None else None
        rate = int.from_bytes(entry[84:88], "big")
        return Source("m4a", True, alac, rate, entry[73], seconds_known)
    return "its codec is not one converted as it streams"

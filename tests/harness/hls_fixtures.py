"""Made-up HLS audio for the fake add-on and the joiner's tests: ffmpeg's hls muxer over a
synthetic tone (as ``tone`` makes it), in 2-second segments, the entry playlist always
``out.m3u8``. Built once and cached, like the tones.

Layouts: ``fmp4`` (AAC at 128 kbit/s in fragmented MP4 after an ``#EXT-X-MAP``), ``ts``
(AAC in MPEG-TS), ``ranges`` (MPEG-TS as byte ranges of one file), ``fmp4-ranges`` (the
same in fragmented MP4), ``mp3`` (MP3 at 192 kbit/s in MPEG-TS), ``flac`` (FLAC in
fragmented MP4), ``opus`` (Opus in fragmented MP4), ``packed`` (ADTS AAC segments, each
starting with an ID3 tag of its timestamp, as packed audio is), ``master`` (a master
playlist of three variants in fragmented MP4: AAC at 96 kbit/s and 22.05 kHz, AAC at
256 kbit/s, FLAC - the variants' playlists ``v_0.m3u8`` to ``v_2.m3u8``), ``ac3`` and
``eac3`` (AC-3 and E-AC-3 at 384 kbit/s in MPEG-TS), ``packed-ac3`` and ``packed-eac3``
(packed AC-3 and E-AC-3).

Playlists in two parts, the tone twice, a discontinuity between them (each part's
timestamps start again) - which Shijhon refuses: ``ts-parts`` (AAC in MPEG-TS),
``fmp4-parts`` (AAC in fragmented MP4, each part after its own initialization section).

``encrypted`` makes a copy of a layout whose segments are encrypted with AES-128 (CBC,
PKCS7 padding, each segment on its own) by ``key.bin``, as packagers do: ffmpeg's muxer
writes no encrypted fragmented MP4.
"""

from __future__ import annotations

import base64
import re
import shutil
import struct
import subprocess
import uuid
from pathlib import Path

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from tests.harness.library import frequency_for, tone
from tests.harness.paths import cache_dir, file_lock

KEY = bytes(range(16))  # the made-up key of ``encrypted``
IV = bytes(range(16, 32))  # its stated IV (``iv="stated"``)
_FMP4 = ["-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init.mp4"]
_AAC = ["-c:a", "aac", "-b:a", "128k"]
_FLAC = ["-c:a", "flac", "-strict", "experimental"]  # (FLAC in MP4: experimental before 6.0)
LAYOUTS = {
    "fmp4": [*_AAC, *_FMP4, "-hls_segment_filename", "seg_%d.m4s"],
    "ts": [*_AAC, "-hls_segment_filename", "seg_%d.ts"],
    "ranges": [*_AAC, "-hls_flags", "single_file", "-hls_segment_filename", "all.ts"],
    "fmp4-ranges": [
        *_AAC, "-hls_segment_type", "fmp4", "-hls_flags", "single_file",
        "-hls_segment_filename", "all.mp4",
    ],
    "mp3": ["-c:a", "libmp3lame", "-b:a", "192k", "-hls_segment_filename", "seg_%d.ts"],
    "flac": [*_FLAC, *_FMP4, "-hls_segment_filename", "seg_%d.m4s"],
    "opus": ["-c:a", "libopus", "-b:a", "128k", *_FMP4, "-hls_segment_filename", "seg_%d.m4s"],
    "ac3": ["-c:a", "ac3", "-b:a", "384k", "-hls_segment_filename", "seg_%d.ts"],
    "eac3": ["-c:a", "eac3", "-b:a", "384k", "-hls_segment_filename", "seg_%d.ts"],
}  # fmt: skip
_PACKED = {
    "packed": (_AAC, "adts", "aac"),
    "packed-ac3": (["-c:a", "ac3", "-b:a", "384k"], "ac3", "ac3"),
    "packed-eac3": (["-c:a", "eac3", "-b:a", "384k"], "eac3", "eac3"),
}
_PARTS = {"ts-parts": ("ts", "ts"), "fmp4-parts": ("fmp4", "fmp4")}
_MASTER = [
    "-map", "0:a", "-map", "0:a", "-map", "0:a",
    "-c:a:0", "aac", "-b:a:0", "96k", "-ar:a:0", "22050",
    "-c:a:1", "aac", "-b:a:1", "256k",
    "-c:a:2", "flac", "-strict", "experimental",
    "-hls_segment_type", "fmp4", "-var_stream_map", "a:0 a:1 a:2",
    "-master_pl_name", "out.m3u8", "-hls_fmp4_init_filename", "init_%v.mp4",
    "-hls_segment_filename", "s_%v_%d.m4s",
]  # fmt: skip
# The media playlists of ``master``'s variants: AAC 96k, AAC 256k, FLAC.
AAC_96, AAC_256, FLAC = "v_0.m3u8", "v_1.m3u8", "v_2.m3u8"
# Their codecs, as packagers name them (ffmpeg 6.1 names none for FLAC).
_CODECS = {AAC_96: "mp4a.40.2", AAC_256: "mp4a.40.2", FLAC: "fLaC"}
_URI = re.compile(r'URI="([^"]*)"')


def hls_audio(seed: str, seconds: float = 6, layout: str = "fmp4") -> Path:
    """A folder with ``out.m3u8`` and its segments: ``seed``'s tone in 2-second segments."""
    frequency = frequency_for(seed)
    folder = cache_dir() / "test-hls" / f"{frequency}-{seconds:g}-{layout}"
    if (folder / "out.m3u8").exists():
        return folder
    source = tone(frequency, seconds, "flac")
    with file_lock(cache_dir() / "test-hls" / ".lock"):
        if (folder / "out.m3u8").exists():
            return folder
        partial = folder.with_name(f"partial-{uuid.uuid4().hex}")
        partial.mkdir(parents=True)
        if layout in _PACKED:
            _packed(source, partial, *_PACKED[layout])
        elif layout in _PARTS:
            _parts(source, partial, *_PARTS[layout])
        else:
            options = _MASTER if layout == "master" else LAYOUTS[layout]
            target = "v_%v.m3u8" if layout == "master" else "out.m3u8"
            subprocess.run(
                [
                    "ffmpeg", "-nostdin", "-v", "error", "-i", str(source), *options,
                    "-f", "hls", "-hls_time", "2", "-hls_playlist_type", "vod", target,
                ],
                check=True, cwd=partial,
            )  # fmt: skip
            if layout == "master":
                _name_codecs(partial / "out.m3u8")
        if folder.exists():
            shutil.rmtree(folder)
        partial.rename(folder)
    return folder


def _name_codecs(master: Path) -> None:
    """Each variant of ``master`` with its codec named (``CODECS``), as ``_CODECS`` has it."""
    lines = master.read_text().splitlines()
    for at, line in enumerate(lines[:-1]):
        if line.startswith("#EXT-X-STREAM-INF:") and "CODECS=" not in line:
            lines[at] = f'{line},CODECS="{_CODECS[lines[at + 1].strip()]}"'
    master.write_text("\n".join([*lines, ""]))


def _parts(source: Path, folder: Path, first: str, second: str) -> None:
    """A playlist of two parts, each the tone in ``first``'s and ``second``'s layout (its
    own files, named ``a_``... and ``b_``...), a discontinuity between them."""
    lines = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-TARGETDURATION:3", "#EXT-X-PLAYLIST-TYPE:VOD"]
    for prefix, layout in (("a_", first), ("b_", second)):
        options = list(LAYOUTS[layout])
        for flag in ("-hls_segment_filename", "-hls_fmp4_init_filename"):
            if flag in options:
                at = options.index(flag) + 1
                options[at] = prefix + options[at]
        subprocess.run(
            [
                "ffmpeg", "-nostdin", "-v", "error", "-i", str(source), *options,
                "-f", "hls", "-hls_time", "2", "-hls_playlist_type", "vod", f"{prefix}.m3u8",
            ],
            check=True, cwd=folder,
        )  # fmt: skip
        own = (folder / f"{prefix}.m3u8").read_text().splitlines()
        body = [
            line
            for line in own
            if line.startswith(("#EXTINF", "#EXT-X-MAP")) or (line and not line.startswith("#"))
        ]
        if prefix == "b_":
            lines.append("#EXT-X-DISCONTINUITY")
        lines += body
    (folder / "out.m3u8").write_text("\n".join([*lines, "#EXT-X-ENDLIST", ""]))


def _packed(source: Path, folder: Path, codec: list[str], muxer: str, suffix: str) -> None:
    """Packed audio segments (``muxer``: ADTS, AC-3, E-AC-3), each with an ID3 tag of its
    timestamp first (as RFC 8216 asks of packed audio), and a playlist of them."""
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-v", "error", "-i", str(source), *codec,
            "-f", "segment", "-segment_time", "2", "-segment_format", muxer,
            "-segment_list", "list.csv", "-segment_list_type", "csv", f"seg_%d.{suffix}",
        ],
        check=True, cwd=folder,
    )  # fmt: skip
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:3", "#EXT-X-PLAYLIST-TYPE:VOD"]
    for row in (folder / "list.csv").read_text().splitlines():
        name, start, end = row.split(",")
        path = folder / name
        path.write_bytes(_timestamp(round(float(start) * 90000)) + path.read_bytes())
        lines += [f"#EXTINF:{float(end) - float(start):.6f},", name]
    (folder / "list.csv").unlink()
    (folder / "out.m3u8").write_text("\n".join([*lines, "#EXT-X-ENDLIST", ""]))


def _timestamp(ticks: int) -> bytes:
    """An ID3v2.4 tag with the PRIV frame of a packed audio segment's timestamp (90 kHz)."""
    owner = b"com.apple.streaming.transportStreamTimestamp\x00"
    data = owner + struct.pack(">Q", ticks & ((1 << 33) - 1))
    frame = b"PRIV" + _synchsafe(len(data)) + b"\x00\x00" + data
    return b"ID3\x04\x00\x00" + _synchsafe(len(frame)) + frame


def _synchsafe(value: int) -> bytes:
    return bytes((value >> shift) & 0x7F for shift in (21, 14, 7, 0))


def encrypted(
    folder: Path,
    *,
    iv: str = "sequence",
    init: bool = False,
    inline: bool = False,
    playlist: str = "out.m3u8",
) -> Path:
    """A copy of ``folder`` whose media playlist ``playlist`` has its segments encrypted
    with AES-128 by ``KEY`` (``key.bin`` beside them, or in a ``data:`` address with
    ``inline``): ``iv`` "sequence" (each segment's media sequence number) or "stated"
    (``IV``); ``init``: its initialization section too (by the stated IV). Byte ranges of
    one file are encrypted each on its own, the file written again of them."""
    flags = f"{iv}{'-init' if init else ''}{'-inline' if inline else ''}"
    copy = folder.with_name(f"{folder.name}-aes-{flags}-{playlist.removesuffix('.m3u8')}")
    if (copy / "done").exists():
        return copy
    with file_lock(folder.parent / ".lock"):
        if (copy / "done").exists():
            return copy
        if copy.exists():
            shutil.rmtree(copy)
        shutil.copytree(folder, copy)
        (copy / "key.bin").write_bytes(KEY)
        address = (
            "data:text/plain;base64," + base64.b64encode(KEY).decode() if inline else "key.bin"
        )
        stated = f",IV=0x{IV.hex()}" if iv == "stated" or init else ""
        key_line = f'#EXT-X-KEY:METHOD=AES-128,URI="{address}"{stated}'
        lines = (copy / playlist).read_text().splitlines()
        number = next(
            (int(x.split(":", 1)[1]) for x in lines if x.startswith("#EXT-X-MEDIA-SEQUENCE:")), 0
        )
        out: list[str] = []
        span: tuple[int, int] | None = None  # the next segment's byte range (length, offset)
        rewritten: dict[str, tuple[bytes, bytearray]] = {}  # a ranged file: before, after
        for line in lines:
            if line.startswith("#EXT-X-MAP:") and init:
                found = _URI.search(line)
                assert found is not None
                path = copy / found[1]
                path.write_bytes(_encrypt(path.read_bytes(), IV))
                out += [key_line, line]
                continue
            if line.startswith("#EXTINF") and key_line not in out:
                out.append(key_line)
            if line.startswith("#EXT-X-BYTERANGE:"):
                length, _, offset = line.split(":", 1)[1].partition("@")
                span = (int(length), int(offset))
                continue
            if line and not line.startswith("#"):
                segment_iv = IV if stated else number.to_bytes(16, "big")
                number += 1
                path = copy / line
                if span is None:
                    path.write_bytes(_encrypt(path.read_bytes(), segment_iv))
                else:
                    length, offset = span
                    original = (folder / line).read_bytes()
                    if line not in rewritten:  # (an initialization section before stays)
                        rewritten[line] = (original, bytearray(original[:offset]))
                    piece = _encrypt(original[offset : offset + length], segment_iv)
                    written = rewritten[line][1]
                    out.append(f"#EXT-X-BYTERANGE:{len(piece)}@{len(written)}")
                    written += piece
                    span = None
            out.append(line)
        for line, (_, written) in rewritten.items():
            (copy / line).write_bytes(bytes(written))
        (copy / playlist).write_text("\n".join(out) + "\n")
        (copy / "done").write_text("")
    return copy


def _encrypt(data: bytes, iv: bytes) -> bytes:
    padder = padding.PKCS7(128).padder()
    padded = padder.update(data) + padder.finalize()
    encryptor = Cipher(algorithms.AES(KEY), modes.CBC(iv)).encryptor()
    return encryptor.update(padded) + encryptor.finalize()


def absolute(text: str, base: str) -> str:
    """A playlist with its relative addresses - its lines' and ``URI`` attributes' - made
    absolute under ``base`` (another origin's folder)."""

    def one(match: re.Match[str]) -> str:
        uri = match[1]
        return match[0] if uri.startswith(("data:", "http")) else f'URI="{base}{uri}"'

    lines = []
    for line in text.splitlines():
        if line and not line.startswith("#") and not line.startswith("http"):
            line = base + line
        lines.append(_URI.sub(one, line))
    return "\n".join(lines) + "\n"


def ranged(data: bytes, wanted: str | None) -> tuple[int, bytes, dict[str, str]]:
    """``data`` as a range-honoring origin answers a request with ``Range: wanted`` (None:
    none): its status, body and headers (Content-Range, a 416 past its end)."""
    if not wanted or not wanted.startswith("bytes="):
        return 200, data, {}
    first, _, last = wanted[6:].partition("-")
    if not first:  # (a suffix)
        start = max(0, len(data) - int(last))
        end = len(data) - 1
    else:
        start, end = int(first), min(int(last) if last else len(data) - 1, len(data) - 1)
    if start >= len(data):
        return 416, b"", {"content-range": f"bytes */{len(data)}"}
    return 206, data[start : end + 1], {"content-range": f"bytes {start}-{end}/{len(data)}"}

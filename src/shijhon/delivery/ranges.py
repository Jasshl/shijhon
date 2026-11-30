"""Byte ranges: a client's range, widened for the length check and cut back to it, and
the headers of a ranged answer.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace

import httpx

from shijhon.delivery.addon import StreamInfo
from shijhon.delivery.length import PEEK_BYTES
from shijhon.delivery.plays import Opened, Pin

_RANGE = re.compile(r"^bytes=(\d*)-(\d*)$")
_TYPES = {
    "flac": "audio/flac",
    "alac": "audio/mp4",
    "aac": "audio/mp4",
    "m4a": "audio/mp4",
    "mp4": "audio/mp4",
    "mp3": "audio/mpeg",
    "mpeg": "audio/mpeg",
    "ogg": "audio/ogg",
    "opus": "audio/ogg",
    "vorbis": "audio/ogg",
    "wav": "audio/wav",
}


@dataclass(frozen=True)
class ByteRange:
    start: int | None  # None: suffix range
    end: int | None

    @classmethod
    def parse(cls, header: str | None) -> ByteRange | None:
        if not header:
            return None
        unit, _, listed = header.strip().partition("=")
        members = [member for member in listed.split(",") if member.strip()]
        if len(members) != 1:
            # Several ranges at once: answered with the whole file, as HTTP allows
            # (RFC 9110, 14.2) - no player asks for audio so, and no answer in parts is made.
            return None
        match = _RANGE.match(f"{unit}={members[0].strip()}")
        if not match or not any(match.groups()):
            return None
        start = int(match.group(1)) if match.group(1) else None
        end = int(match.group(2)) if match.group(2) else None
        if start is not None and end is not None and end < start:
            return None
        return cls(start, end)

    @property
    def at_zero(self) -> bool:
        return self.start == 0

    def header(self) -> str:
        start = "" if self.start is None else str(self.start)
        end = "" if self.end is None else str(self.end)
        return f"bytes={start}-{end}"

    def resolve(self, total: int) -> tuple[int, int] | None:
        """Absolute (first, last) for a representation of ``total`` bytes; None if unsatisfiable."""
        if self.start is None:
            if not self.end:
                return None
            return max(0, total - self.end), total - 1
        if self.start >= total:
            return None
        return self.start, total - 1 if self.end is None else min(self.end, total - 1)


# A client's short range at byte zero (a probe of two bytes, warm-ahead's one) is asked from
# the source as this many first bytes - as many as reading a length may need (a large ID3
# tag) - so their length is read before the client gets any. Only what decides is read.
PROBE_BYTES = PEEK_BYTES


def _starts_at_zero(response: httpx.Response) -> bool:
    if response.status_code == 200:
        return True
    told = str(response.headers.get("content-range", "")).removeprefix("bytes ")
    return bool(told.split("-", 1)[0] == "0")


def _probed(pin: Pin, requested: ByteRange | None, head: bool) -> ByteRange | None:
    """The range to ask the source for: a short one at byte zero on a link whose length is
    not read yet becomes its first ``PROBE_BYTES`` (then cut back to the client's)."""
    if (
        head
        or pin.checked
        or requested is None
        or requested.start != 0
        or requested.end is None
        or requested.end >= PROBE_BYTES - 1
    ):
        return requested
    return ByteRange(0, PROBE_BYTES - 1)


def _narrowed(
    opened: Opened, asked: ByteRange | None, requested: ByteRange | None, total: int | None
) -> Opened:
    """The source's answer to a widened range (``_probed``), cut back to the client's - never
    past what the source sent. A 200 (its total unknown) goes as the source sent it."""
    if asked is requested or requested is None or opened.body is None:
        return opened
    if opened.status != 206 or requested.start is None or requested.end is None:
        return opened
    sent = _sent_last(opened.headers)
    first, last = requested.start, requested.end
    if sent is not None:
        last = min(last, sent)
    # (The size the answer itself tells: a file in final form has another than its link's.)
    told = _sent_total(opened.headers)
    total = told if told is not None else total
    if total is not None:
        last = min(last, total - 1)
    if last < first:
        return opened
    kept = [(k, v) for k, v in opened.headers if k not in (b"content-range", b"content-length")]
    size = "*" if total is None else str(total)
    ranged = [
        (b"content-range", f"bytes {first}-{last}/{size}".encode()),
        (b"content-length", str(last - first + 1).encode()),
    ]
    return replace(opened, status=206, headers=kept + ranged, body=_slice(opened.body, first, last))


def _sent_last(headers: list[tuple[bytes, bytes]]) -> int | None:
    """The last byte an answer's Content-Range says it holds."""
    for key, value in headers:
        if key == b"content-range":
            match = re.match(rb"bytes (\d+)-(\d+)/", value)
            return int(match.group(2)) if match else None
    return None


def _sent_total(headers: list[tuple[bytes, bytes]]) -> int | None:
    """The file's size an answer's Content-Range tells."""
    for key, value in headers:
        if key == b"content-range":
            match = re.match(rb"bytes \d+-\d+/(\d+)$", value)
            return int(match.group(1)) if match else None
    return None


def _total(response: httpx.Response) -> int | None:
    content_range = response.headers.get("content-range", "")
    if "/" in content_range:
        total = content_range.rsplit("/", 1)[1]
        return int(total) if total.isdigit() else None
    length = response.headers.get("content-length", "")
    return int(length) if response.status_code == 200 and length.isdigit() else None


def _range_headers(first: int, last: int, total: int) -> list[tuple[bytes, bytes]]:
    return [
        (b"content-range", f"bytes {first}-{last}/{total}".encode()),
        (b"content-length", str(last - first + 1).encode()),
    ]


def _content_type(header: str | None, info: StreamInfo) -> str:
    value = (header or "").split(";")[0].strip().lower()
    if value.startswith("audio/") or value in ("video/mp4", "application/ogg"):
        return "audio/mp4" if value == "video/mp4" else value
    for hint in (info.format, info.container, info.codec):
        if hint and hint in _TYPES:
            return _TYPES[hint]
    suffix = httpx.URL(info.url).path.rsplit(".", 1)[-1].lower()
    return _TYPES.get(suffix, "application/octet-stream")


async def _slice(chunks: AsyncIterator[bytes], first: int, last: int) -> AsyncIterator[bytes]:
    offset = 0
    async for chunk in chunks:
        end = offset + len(chunk)
        if end > first:
            yield chunk[max(0, first - offset) : last - offset + 1]
        offset = end
        if offset > last:
            return

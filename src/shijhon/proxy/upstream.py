"""Talking to Navidrome: forward requests byte for byte and relay responses as streams.

Response status, headers (including ``Content-Length``, ``ETag`` and ``Content-Range``)
and body pass through unchanged; only hop-by-hop headers are dropped. Bodies are never
buffered, and a client that goes away simply ends the relay.
"""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable, MutableMapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import anyio
import httpx

from shijhon.navidrome import connect

if TYPE_CHECKING:
    from shijhon.proxy.auth import Caller
    from shijhon.proxy.params import RestCall
    from shijhon.views.answers import LibraryAnswer

log = logging.getLogger(__name__)

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]

HOP_BY_HOP = {
    b"connection",
    b"keep-alive",
    b"proxy-authenticate",
    b"proxy-authorization",
    b"proxy-connection",
    b"te",
    b"trailer",
    b"trailers",
    b"transfer-encoding",
    b"upgrade",
}
# The body is re-framed by httpx, so its length header is set there.
_REQUEST_DROP = HOP_BY_HOP | {b"content-length"}


def connection_headers(headers: list[tuple[bytes, bytes]]) -> set[bytes]:
    """Header names nominated as hop-by-hop by every Connection field."""
    return {
        token.strip().lower()
        for name, value in headers
        if name.lower() == b"connection"
        for token in value.split(b",")
        if token.strip()
    }


class LibraryView(Protocol):
    async def __call__(
        self, call: RestCall, *, caller: Caller | None = None
    ) -> LibraryAnswer | None: ...


def request_headers(
    headers: list[tuple[bytes, bytes]], *, keep_length: bool = False
) -> list[tuple[bytes, bytes]]:
    drop = (HOP_BY_HOP if keep_length else _REQUEST_DROP) | connection_headers(headers)
    return [(k, v) for k, v in headers if k.lower() not in drop]


def _escape(raw: bytes) -> bytes:
    """Percent-encode bytes that may not appear raw in a request target (non-ASCII,
    spaces, controls); everything else is passed on exactly as the client sent it."""
    return re.sub(rb"[^\x21-\x7e]", lambda m: b"%%%02X" % m.group(0)[0], raw)


class Upstream:
    """Pooled HTTP client for Navidrome."""

    def __init__(self, base_url: str, *, timeout: float = 30.0, socket: Path | None = None) -> None:
        self.base = httpx.URL(base_url.rstrip("/"))
        self.client = connect.async_client(
            socket,
            timeout=httpx.Timeout(timeout, read=None),
            limits=httpx.Limits(max_connections=256, max_keepalive_connections=64),
            follow_redirects=False,
        )
        # Optional selected-library adapter. Only enumerations are intercepted; raw
        # forwarding and direct media access retain Navidrome's permission checks.
        self.library_answer: LibraryView | None = None

    def url(self, raw_path: bytes, query: bytes = b"") -> httpx.URL:
        prefix = self.base.raw_path.rstrip(b"/")
        target = prefix + _escape(raw_path) + (b"?" + _escape(query) if query else b"")
        return self.base.copy_with(raw_path=target)

    async def send(
        self,
        method: str,
        raw_path: bytes,
        query: bytes,
        headers: list[tuple[bytes, bytes]],
        body: bytes | AsyncIterator[bytes] | None,
    ) -> httpx.Response:
        """Send exactly these headers (no client defaults) and return a streaming response."""
        request = httpx.Request(method, self.url(raw_path, query), headers=headers, content=body)
        return await self.client.send(request, stream=True)

    async def aclose(self) -> None:
        await self.client.aclose()


async def stream_request_body(receive: Receive) -> AsyncIterator[bytes]:
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            raise anyio.EndOfStream
        yield message.get("body", b"")
        if not message.get("more_body", False):
            return


async def read_body(receive: Receive, limit: int) -> tuple[bytes, bool]:
    """Read the body as far as ``limit`` bytes allow. Returns (bytes read, ended): the
    whole body when it ended within the limit; otherwise what was read when the limit was
    passed (more than ``limit`` bytes), the rest - if it has not ended - still to come."""
    chunks, size = [], 0
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            raise anyio.EndOfStream
        chunk = message.get("body", b"")
        chunks.append(chunk)
        size += len(chunk)
        ended = not message.get("more_body", False)
        if ended or size > limit:
            return b"".join(chunks), ended


async def relay(
    response: httpx.Response,
    receive: Receive,
    send: Send,
    *,
    head: bool = False,
    headers: list[tuple[bytes, bytes]] | None = None,
    report: Report | None = None,
) -> None:
    """Relay a streaming upstream response to the client (``report``: as ``send_stream``)."""
    await send_stream(
        receive,
        send,
        response.status_code,
        headers if headers is not None else response_headers(response),
        None if head else response.aiter_raw(),
        response.aclose,
        report=report,
    )


# How a streamed answer ended, for ``send_stream``'s ``report``.
SENT_WHOLE = "sent to its end"
CLIENT_LEFT = "the client disconnected"
STOPPED = "stopped"
SHORT = "delivery failed (it ended short of its length)"


class Report(Protocol):
    """Told about a streamed answer (``send_stream``): once its first bytes of body were
    handed on (``first``; an answer without any never is), and once it ended, the bytes
    handed on and how it ended (one of the above, or why its delivery failed: its kind of
    error). Neither may wait or do I/O; what either raises is logged, never the answer's."""

    def first(self) -> None: ...

    def ended(self, sent: int, ending: str) -> None: ...


def _tell(report: Report, sent: int | None, ending: str = "") -> None:
    """``report`` told (``sent`` None: of its first bytes), whatever it raises."""
    try:
        if sent is None:
            report.first()
        else:
            report.ended(sent, ending)
    except Exception as exc:  # (a report never decides an answer)
        log.warning("a streamed answer's report failed: %s", type(exc).__name__)


def _promised(status: int, headers: list[tuple[bytes, bytes]]) -> int | None:
    """The body length an audio answer's headers promise (None: none told)."""
    if status not in (200, 206):
        return None
    for name, value in headers:
        if name.lower() == b"content-length":
            text = value.decode("latin-1").strip()
            return int(text) if text.isascii() and text.isdigit() else None
    return None


def _finish(
    report: Report,
    status: int,
    headers: list[tuple[bytes, bytes]],
    whole: bool,
    sent: int,
    ending: str,
) -> None:
    """``report`` told how a streamed answer ended - an answer short of the length its
    headers promised is a failure - whatever working that out raises."""
    try:
        if ending == SENT_WHOLE and whole:
            promised = _promised(status, headers)
            if promised is not None and sent < promised:
                ending = SHORT
    except Exception as exc:  # (a report never decides an answer)
        log.warning("a streamed answer's report failed: %s", type(exc).__name__)
    _tell(report, sent, ending)


def _failure(exc: BaseException) -> str:
    """What broke a streamed answer, for a report: its kind of error alone."""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return f"delivery failed ({type(exc).__name__})"


async def send_stream(
    receive: Receive,
    send: Send,
    status: int,
    headers: list[tuple[bytes, bytes]],
    body: AsyncIterator[bytes] | None,
    close: Callable[[], Awaitable[None]],
    *,
    report: Report | None = None,
) -> None:
    """Send a response whose body is streamed. Stops quietly when the client leaves.

    uvicorn ignores sends after an HTTP client disconnects, so this watches for
    ``http.disconnect`` itself; otherwise an abandoned stream would be read to the end.
    ``report``: told once the first bytes of body were handed on, and the bytes handed on
    and how the answer ended once it did (what the server sent - not what the client
    received or played). A failure reading the body is the delivery's, one sending it the
    client's; an answer that ends short of the length its headers told is a failure.
    """
    sent, ending, reading = 0, STOPPED, False
    try:
        try:
            await send({"type": "http.response.start", "status": status, "headers": headers})
            if body is None:
                await send({"type": "http.response.body", "body": b"", "more_body": False})
                ending = SENT_WHOLE
                return
            async with anyio.create_task_group() as tg:
                tg.start_soon(_cancel_on_disconnect, receive, tg.cancel_scope)
                chunks = body.__aiter__()
                while True:
                    reading = True
                    try:
                        chunk = await chunks.__anext__()
                    except StopAsyncIteration:
                        break
                    reading = False
                    if chunk:
                        await send({"type": "http.response.body", "body": chunk, "more_body": True})
                        sent += len(chunk)
                        if report is not None and sent == len(chunk):
                            _tell(report, None)  # (after its first bytes went out)
                reading = False
                await send({"type": "http.response.body", "body": b"", "more_body": False})
                ending = SENT_WHOLE
                tg.cancel_scope.cancel()
            if ending != SENT_WHOLE:
                ending = CLIENT_LEFT  # (its disconnect ended the task group)
        except* OSError as group:
            if reading:  # (the body's source, not the client)
                ending = _failure(group)
                log.warning("a streamed answer's body failed: %s", ending)
            else:
                ending = CLIENT_LEFT
                log.debug("client disconnected")
        except* httpx.HTTPError as group:
            ending = _failure(group)
            log.warning("upstream response ended early: %s", type(group.exceptions[0]).__name__)
    except BaseException as exc:
        if not isinstance(exc, anyio.get_cancelled_exc_class()):
            ending = _failure(exc)
        raise
    finally:
        try:
            await close()
        finally:
            if report is not None:
                _finish(report, status, headers, body is not None, sent, ending)


async def _cancel_on_disconnect(receive: Receive, scope: anyio.CancelScope) -> None:
    while (await receive())["type"] != "http.disconnect":
        pass
    scope.cancel()


def response_headers(response: httpx.Response) -> list[tuple[bytes, bytes]]:
    return request_headers(response.headers.raw, keep_length=True)


async def send_bytes(
    send: Send,
    status: int,
    body: bytes,
    headers: list[tuple[bytes, bytes]],
    *,
    head: bool = False,
) -> None:
    out = request_headers(headers)
    out.append((b"content-length", str(len(body)).encode()))
    try:
        await send({"type": "http.response.start", "status": status, "headers": out})
        await send({"type": "http.response.body", "body": b"" if head else body})
    except OSError:
        log.debug("client disconnected")

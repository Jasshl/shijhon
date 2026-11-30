"""A streamed answer tells when its first bytes of body went out and, once it ended, the
bytes it handed on and how it ended (``send_stream``'s ``report``): sent to its end, the
client gone, or its delivery failed - a failure reading the body is the delivery's, one
sending it the client's, and an answer short of its told length a failure."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from typing import Any

import anyio
import httpx
import pytest

from shijhon.proxy.upstream import CLIENT_LEFT, SENT_WHOLE, SHORT, send_stream

pytestmark = pytest.mark.anyio


class Told:
    """A report that notes what it is told, and when."""

    def __init__(self, raises: bool = False) -> None:
        self.events: list[tuple[str, Any]] = []
        self.raises = raises

    def first(self) -> None:
        self.events.append(("first", time.monotonic()))
        if self.raises:
            raise RuntimeError("a broken report")

    def ended(self, sent: int, ending: str) -> None:
        self.events.append(("ended", (sent, ending)))
        if self.raises:
            raise RuntimeError("a broken report")

    @property
    def end(self) -> tuple[int, str]:
        assert self.events[-1][0] == "ended"
        return self.events[-1][1]  # type: ignore[no-any-return]


async def _chunks(count: int, *, size: int = 100) -> AsyncIterator[bytes]:
    for _ in range(count):
        yield b"x" * size


async def _send(
    body: AsyncIterator[bytes] | None,
    *,
    headers: list[tuple[bytes, bytes]] | None = None,
    leaves: anyio.Event | None = None,
    send_fails_after: int | None = None,
    report: Told | None = None,
) -> tuple[Told, list[float], bool]:
    """The answer sent; its report, when each body chunk went out, and whether it was
    closed."""
    told = report or Told()
    sends: list[float] = []
    closed = [False]

    async def receive() -> dict[str, Any]:
        if leaves is None:
            await anyio.sleep_forever()
        else:
            await leaves.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body" and message.get("body"):
            if send_fails_after is not None and len(sends) >= send_fails_after:
                raise OSError("the client's connection is gone")
            sends.append(time.monotonic())

    async def close() -> None:
        closed[0] = True

    await send_stream(receive, send, 200, headers or [], body, close, report=told)
    return told, sends, closed[0]


async def test_an_answer_sent_to_its_end() -> None:
    told, _, closed = await _send(_chunks(3))
    assert closed and told.end == (300, SENT_WHOLE)
    assert [e for e, _ in told.events] == ["first", "ended"]


async def test_the_first_bytes_are_told_once_they_went_out() -> None:
    """A body whose first bytes come late (an empty chunk first, then a wait): its first
    bytes are told after they were sent, never when its headers went out."""

    async def late() -> AsyncIterator[bytes]:
        yield b""
        await anyio.sleep(0.12)
        yield b"audio"

    began = time.monotonic()
    told, sends, _ = await _send(late())
    first = told.events[0]
    assert first[0] == "first" and first[1] >= sends[0] and first[1] - began >= 0.11


async def test_an_answer_without_a_body_tells_no_first_bytes() -> None:
    told, _, closed = await _send(None)
    assert closed and told.events == [("ended", (0, SENT_WHOLE))]


async def test_a_client_that_leaves() -> None:
    leaves = anyio.Event()

    async def body() -> AsyncIterator[bytes]:
        async for chunk in _chunks(2):
            yield chunk
        leaves.set()
        while True:
            await anyio.sleep(0.05)
            yield b"x" * 100

    told, _, closed = await _send(body(), leaves=leaves)
    sent, ending = told.end
    assert closed and ending == CLIENT_LEFT and 200 <= sent < 10_000


async def test_a_send_that_fails_is_the_client_s() -> None:
    told, _, closed = await _send(_chunks(5), send_fails_after=2)
    assert closed and told.end == (200, CLIENT_LEFT)


async def test_a_body_read_that_fails_is_the_delivery_s() -> None:
    """A read error of the body's source (a held file, say) while the client stays."""

    async def body() -> AsyncIterator[bytes]:
        yield b"x"
        raise OSError("the held file could not be read")

    told, _, closed = await _send(body())
    assert closed and told.end == (1, "delivery failed (OSError)")


async def test_an_add_on_answer_that_breaks_off() -> None:
    async def body() -> AsyncIterator[bytes]:
        yield b"x" * 200
        raise httpx.RemoteProtocolError("private text with no address in it")

    told, _, _ = await _send(body())
    assert told.end == (200, "delivery failed (RemoteProtocolError)")


async def test_an_answer_short_of_its_length_is_a_failure() -> None:
    told, _, _ = await _send(_chunks(2), headers=[(b"content-length", b"1000")])
    assert told.end == (200, SHORT)
    told, _, _ = await _send(_chunks(2), headers=[(b"content-length", b"200")])
    assert told.end == (200, SENT_WHOLE)


async def test_a_report_that_raises_changes_nothing() -> None:
    told, sends, closed = await _send(_chunks(3), report=Told(raises=True))
    assert closed and len(sends) == 3 and told.end == (300, SENT_WHOLE)


async def test_a_length_that_is_no_number_changes_nothing() -> None:
    told, _, closed = await _send(_chunks(2), headers=[(b"content-length", "²".encode())])
    assert closed and told.end == (200, SENT_WHOLE)


async def test_a_report_that_cannot_be_made_never_stops_navidrome_s_answer() -> None:
    """The proxy's forward with a report factory that raises: Navidrome's answer is sent
    as it came, and its response is closed."""
    from shijhon.proxy.app import ProxyApp
    from shijhon.proxy.auth import CredentialChecker
    from shijhon.proxy.upstream import Upstream

    upstream = Upstream("http://navidrome.test")
    closed: list[bool] = []

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"audio bytes"

        async def aclose(self) -> None:
            closed.append(True)

    async def answered(*_: Any) -> httpx.Response:
        return httpx.Response(206, headers={"content-type": "audio/flac"}, stream=Stream())

    upstream.send = answered  # type: ignore[method-assign]
    proxy = ProxyApp(upstream, CredentialChecker(upstream))
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    async def receive() -> dict[str, Any]:
        await anyio.sleep_forever()
        return {}

    def broken(status: int, headers: list[tuple[bytes, bytes]]) -> Told:
        raise RuntimeError("a broken report")

    await proxy._send_upstream(
        "GET", b"/rest/stream", b"", [], None, receive, send, reported=broken
    )
    await upstream.aclose()
    assert sent[0]["status"] == 206
    assert b"".join(m.get("body", b"") for m in sent[1:]) == b"audio bytes"
    assert closed

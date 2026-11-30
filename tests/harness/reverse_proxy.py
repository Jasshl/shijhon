"""A small reverse proxy on a real socket, as one stands in front of Shijhon.

It does what a TLS reverse proxy is asked to do (docs/deployment.md): it passes the
request's path and query on byte for byte - percent-escapes as the client sent them -,
keeps the ``Host`` header, appends the client's address to ``X-Forwarded-For`` and says
``X-Forwarded-Proto``. Responses stream back with their status and headers (``Location``,
``Set-Cookie``, ``Content-Range``) untouched.

Routes are path prefixes, the longest first: several applications can share one host,
each under its own path, as behind a real proxy. A path no route has gets the proxy's own
404.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from typing import Any

import httpx

HOP_BY_HOP = {
    b"connection",
    b"keep-alive",
    b"proxy-authenticate",
    b"proxy-authorization",
    b"te",
    b"trailer",
    b"transfer-encoding",
    b"upgrade",
}


class ReverseProxy:
    """``routes``: path prefix -> the address of the application behind it. A request
    whose path is the prefix or begins with it and a slash goes there, its path unchanged
    (no prefix is stripped: an application under a path is configured with it).
    ``proto``: what the proxy says in ``X-Forwarded-Proto`` (the scheme it was reached
    with, were it a TLS proxy)."""

    def __init__(self, routes: Mapping[str, str], *, proto: str = "https") -> None:
        self.routes = sorted(routes.items(), key=lambda item: -len(item[0]))
        self.proto = proto
        self.client: httpx.AsyncClient | None = None
        self.loop: Any = None
        self.seen: list[tuple[str, str]] = []  # (method, raw target) of each request

    def target(self, path: str) -> str | None:
        for prefix, address in self.routes:
            if prefix in ("", "/") or path == prefix or path.startswith(prefix + "/"):
                return address
        return None

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    import asyncio

                    self.loop = asyncio.get_running_loop()
                    self.client = httpx.AsyncClient(timeout=60, follow_redirects=False)
                    await send({"type": "lifespan.startup.complete"})
                else:
                    if self.client is not None:
                        await self.client.aclose()
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope["type"] != "http":
            return
        assert self.client is not None
        raw: bytes = scope.get("raw_path") or scope["path"].encode()
        query: bytes = scope.get("query_string", b"")
        target = raw + (b"?" + query if query else b"")
        self.seen.append((scope["method"], target.decode("latin-1")))
        address = self.target(scope["path"])
        if address is None:
            body = b"Not found at the proxy\n"
            await send(
                {
                    "type": "http.response.start",
                    "status": 404,
                    "headers": [
                        (b"content-type", b"text/plain"),
                        (b"content-length", str(len(body)).encode()),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return
        headers = [(k, v) for k, v in scope["headers"] if k.lower() not in HOP_BY_HOP]
        peer = scope["client"][0] if scope.get("client") else "127.0.0.1"
        earlier = [v for k, v in headers if k.lower() == b"x-forwarded-for"]
        headers = [
            (k, v)
            for k, v in headers
            if k.lower() not in (b"x-forwarded-for", b"x-forwarded-proto", b"content-length")
        ]
        headers.append((b"x-forwarded-for", b", ".join([*earlier, peer.encode()])))
        headers.append((b"x-forwarded-proto", self.proto.encode()))
        has_body = scope["method"] not in ("GET", "HEAD")
        url = httpx.URL(address).copy_with(raw_path=target)
        request = httpx.Request(
            scope["method"],
            url,
            headers=headers,  # (the Host header is the client's own)
            content=_body(receive) if has_body else None,
        )
        response = await self.client.send(request, stream=True)
        try:
            await send(
                {
                    "type": "http.response.start",
                    "status": response.status_code,
                    "headers": [
                        (k, v) for k, v in response.headers.raw if k.lower() not in HOP_BY_HOP
                    ],
                }
            )
            if scope["method"] != "HEAD":
                async for chunk in response.aiter_raw():
                    if chunk:
                        await send({"type": "http.response.body", "body": chunk, "more_body": True})
            await send({"type": "http.response.body", "body": b"", "more_body": False})
        finally:
            await response.aclose()


async def _body(receive: Any) -> AsyncIterator[bytes]:
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return
        yield message.get("body", b"")
        if not message.get("more_body", False):
            return

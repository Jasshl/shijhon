"""Add-ons served inside Shijhon's own process: the demo catalog (``shijhon.demo``).

Such an add-on has an address of its own under the reserved top-level domain
``.invalid``, which no name server ever answers, and is an ordinary add-on in every other
respect: it is stored, listed, paced, asked for audio and used as a catalog like one that
runs elsewhere. Only the requests to its address are answered here, by its ASGI
application, instead of going out on the network. The audio links it hands out go out as
any add-on's do, under the network policy.

The add-ons one Shijhon serves are its own: they are held by the resolver it gives every
client it makes for add-ons (``Served``), and ``netpolicy.policy_client`` routes a client
made with it (``Routed``). A request is answered here only when

- its address is the add-on's origin exactly (scheme, host and port);
- it is the request that was made, not a redirect followed from another address (a
  request that went out on the network marks itself, and the hops after it are refused);
- an add-on in the list, on or off, is at that address (``listed``), or it asks for one of
  the paths ``open`` names: the demo's manifest, which is read before the add-on is added
  and asks nothing of anyone. Nothing else reaches the application while no add-on is
  there.

Any other request to such an address fails as one to an unknown name does. A request's
timeout holds as it does over the network: an answer that takes longer is a read timeout.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import anyio
import httpx

Resolver = Callable[[str, int], Awaitable[list[str]]]
Origin = tuple[str, str, int]
# Set on a request that went out on the network; a redirect's request shares the original
# request's extensions, so every later hop of it carries the mark.
OUTSIDE = "shijhon.went_outside"


def origin_of(url: httpx.URL) -> Origin:
    scheme = url.scheme.lower()
    return scheme, url.host.lower(), url.port or {"http": 80, "https": 443}.get(scheme, 0)


@dataclass(frozen=True)
class _App:
    app: Any
    listed: Callable[[], Awaitable[bool]]
    open: frozenset[str]


class Served:
    """The add-ons one Shijhon serves itself, by origin; as a resolver, it resolves every
    name as ``resolver`` does."""

    def __init__(self, resolver: Resolver) -> None:
        self.resolver = resolver
        self._apps: dict[Origin, _App] = {}

    async def __call__(self, host: str, port: int) -> list[str]:
        return await self.resolver(host, port)

    def serve(
        self,
        address: str,
        app: Any,
        *,
        listed: Callable[[], Awaitable[bool]],
        open: frozenset[str] = frozenset(),
    ) -> Callable[[], None]:
        """Answer requests to ``address``'s origin with the ASGI application ``app`` while
        ``listed()`` says an add-on in the list is there; a GET of one of the paths ``open``
        names is answered also before. Returns what stops it."""
        key = origin_of(httpx.URL(address))
        self._apps[key] = _App(app, listed, open)

        def stop() -> None:
            self._apps.pop(key, None)

        return stop

    def find(self, url: httpx.URL) -> _App | None:
        return self._apps.get(origin_of(url))


class Routed(httpx.AsyncBaseTransport):
    """A transport that answers the requests to an add-on ``served`` here, and hands every
    other request to ``inner`` (the network policy's)."""

    def __init__(self, inner: httpx.AsyncBaseTransport, served: Served) -> None:
        self.inner = inner
        self.served = served

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        found = self.served.find(request.url)
        if found is None:  # (an address under .invalid then fails as any unknown name does)
            request.extensions[OUTSIDE] = True
            return await self.inner.handle_async_request(request)
        if request.extensions.get(OUTSIDE):
            raise httpx.ConnectError("a redirect to this address is not followed", request=request)
        opened = request.method == "GET" and request.url.path in found.open
        if not opened and not await found.listed():
            raise httpx.ConnectError("no add-on in the list is at this address", request=request)
        transport = httpx.ASGITransport(
            app=found.app, raise_app_exceptions=False, client=("127.0.0.1", 0)
        )
        timeout = request.extensions.get("timeout", {})
        limits = [timeout.get(name) for name in ("connect", "read")]
        seconds = sum(limit for limit in limits if limit is not None) if any(limits) else None
        with anyio.move_on_after(seconds) as bound:
            response = await transport.handle_async_request(request)
        if bound.cancelled_caught:
            raise httpx.ReadTimeout("no answer in time", request=request)
        return response

    async def aclose(self) -> None:
        await self.inner.aclose()

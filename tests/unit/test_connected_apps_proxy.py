"""Connected apps learn only of requests whose credentials Navidrome accepted (review
should-fix 1): a Subsonic request checked for it or moments before (the checker's cache,
also for a reverse proxy's user header), and a request to Navidrome's own API that it
answered with success."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from shijhon.proxy.app import ProxyApp
from shijhon.proxy.apps import ConnectedApps
from shijhon.proxy.auth import Caller, Refusal
from shijhon.proxy.upstream import Upstream

pytestmark = pytest.mark.anyio


class Checker:
    """Navidrome's verdict on each request, and the cache of recent acceptances."""

    def __init__(self, verdict: Any, cached: bool = False) -> None:
        self.verdict, self.cached, self.checks = verdict, cached, 0
        self.proxy_user_header = b"remote-user"

    async def check(self, call: Any, *, fresh: bool = False) -> Any:
        self.checks += 1
        return self.verdict

    def known(self, call: Any) -> Caller | None:
        return Caller("listener") if self.cached else None


async def proxy_with(checker: Checker, *, handled: bool, native_status: int = 200) -> Any:
    upstream = Upstream("http://native.test")
    proxy = ProxyApp(upstream, checker)  # type: ignore[arg-type]
    proxy.apps = ConnectedApps()

    async def handler(call: Any, ctx: Any) -> None:
        await ctx.caller()  # (a handler that needs the caller asks)

    if handled:
        proxy.handlers["getAlbumList2"] = handler

    async def forward(call: Any, receive: Any, send: Any, **kwargs: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    async def raw(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": native_status, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    proxy.forward_call = forward  # type: ignore[method-assign]
    proxy._forward_raw = raw  # type: ignore[method-assign]
    return proxy, upstream


async def ask(proxy: Any, path: str, headers: dict[str, str] | None = None) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=proxy), base_url="http://proxy.test"
    ) as client:
        return await client.get(path, headers=headers)


REST = "/rest/getAlbumList2?u=listener&t=x&s=y&v=1.16.1&c=Some%20Player&type=newest"


@pytest.mark.parametrize(
    ("verdict", "cached", "handled", "counted"),
    [
        (Caller("listener"), False, True, True),  # checked for this request
        (Refusal(200, [], b"{}"), False, True, False),  # refused (a Subsonic 200)
        (Caller("listener"), False, False, False),  # forwarded, never checked
        (Caller("listener"), True, False, True),  # forwarded, accepted moments ago
    ],
)
async def test_only_accepted_subsonic_requests_count(
    verdict: Any, cached: bool, handled: bool, counted: bool
) -> None:
    checker = Checker(verdict, cached)
    proxy, upstream = await proxy_with(checker, handled=handled)
    try:
        await ask(proxy, REST)
        assert bool(proxy.apps.seen()) == counted
        assert checker.checks == (1 if handled else 0)  # (no check added for the panel)
    finally:
        await upstream.aclose()


async def test_a_reverse_proxys_user_counts_once_accepted() -> None:
    checker = Checker(Caller("listener"))
    proxy, upstream = await proxy_with(checker, handled=True)
    try:
        await ask(proxy, "/rest/getAlbumList2?v=1.16.1&c=Proxied&type=newest",
                  {"remote-user": "listener"})  # fmt: skip
        assert [app.name for app in proxy.apps.seen()] == ["Proxied"]
    finally:
        await upstream.aclose()


SIGNED = {"x-nd-authorization": "Bearer token"}


@pytest.mark.parametrize(
    ("method", "headers", "status", "counted"),
    [
        ("GET", SIGNED, 200, True),
        ("GET", SIGNED, 401, False),
        ("GET", SIGNED, 403, False),
        ("GET", {}, 200, False),  # (no token: not a signed-in caller)
        # A browser's CORS preflight: Navidrome answers it 200 without any token (delta
        # review should-fix 3).
        ("OPTIONS", {"origin": "https://x.test", "access-control-request-method": "GET"},
         200, False),
    ],
)  # fmt: skip
async def test_navidromes_own_api_counts_a_signed_read_it_answered(
    method: str, headers: dict[str, str], status: int, counted: bool
) -> None:
    proxy, upstream = await proxy_with(Checker(None), handled=False, native_status=status)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=proxy), base_url="http://proxy.test"
        ) as client:
            await client.request(method, "/api/album?_start=0&_end=10", headers=headers)
        assert bool(proxy.apps.seen()) == counted
        await ask(proxy, "/api/album?jwt=token&_start=0")  # (the token in the query)
        assert bool(proxy.apps.seen()) == (status == 200)
    finally:
        await upstream.aclose()


async def test_other_methods_cost_no_cache_lookup() -> None:
    """Covers and the like, forwarded unchecked, are not looked up in the checker's cache:
    the request path stays as quick (measured in the report)."""
    checker = Checker(Caller("listener"), cached=True)
    looked: list[Any] = []
    checker.known = lambda call: looked.append(call) or Caller("x")  # type: ignore[method-assign]
    proxy, upstream = await proxy_with(checker, handled=False)
    try:
        await ask(proxy, "/rest/getCoverArt?u=listener&t=x&s=y&v=1.16.1&c=Some%20Player&id=1")
        assert looked == [] and proxy.apps.seen() == []
    finally:
        await upstream.aclose()

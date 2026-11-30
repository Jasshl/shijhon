"""Add-ons served inside Shijhon (``delivery.inprocess``): a client made with a Shijhon's
own resolver answers that Shijhon's served add-ons inside, at their exact origin, while an
add-on in the list is there, and never for a redirect followed from another address;
other addresses go out under the network policy as before."""

from __future__ import annotations

import anyio
import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from shijhon.delivery import inprocess
from shijhon.delivery.netpolicy import USER_AGENT, PolicyTransport, Reach, policy_client

pytestmark = pytest.mark.anyio

ADDRESS = "https://served.example.invalid"


async def unknown(host: str, port: int) -> list[str]:
    raise OSError("no such name")


def app(asked: list[str]) -> Starlette:
    async def manifest(request: Request) -> Response:
        asked.append(request.url.path)
        return JSONResponse({"agent": request.headers.get("user-agent")})

    async def slow(request: Request) -> Response:
        await anyio.sleep(5)
        return JSONResponse({})

    async def broken(request: Request) -> Response:
        raise RuntimeError("a bug")

    return Starlette(
        routes=[Route("/manifest.json", manifest), Route("/slow", slow), Route("/broken", broken)]
    )


def served_here(asked: list[str], listed: list[bool]) -> inprocess.Served:
    served = inprocess.Served(unknown)

    async def is_listed() -> bool:
        return listed[0]

    served.serve(ADDRESS, app(asked), listed=is_listed)
    return served


async def test_a_served_address_is_answered_inside_and_others_go_out_as_before() -> None:
    asked: list[str] = []
    served = served_here(asked, [True])
    async with policy_client(Reach.PUBLIC, timeout=0.5, resolver=served) as http:
        answer = await http.get(f"{ADDRESS}/manifest.json")
        assert answer.status_code == 200 and answer.json() == {"agent": USER_AGENT}
        assert (await http.get(f"{ADDRESS}:443/manifest.json")).status_code == 200
        assert (await http.get(f"{ADDRESS}/broken")).status_code == 500
        with pytest.raises(httpx.ReadTimeout):
            await http.get(f"{ADDRESS}/slow")
        # Another scheme, port or host is not its origin: the policy's resolver, as ever.
        for other in (
            "http://served.example.invalid/manifest.json",
            "https://served.example.invalid:8443/manifest.json",
            "https://other.example.invalid/manifest.json",
        ):
            with pytest.raises(httpx.ConnectError):
                await http.get(other)
    assert asked == ["/manifest.json", "/manifest.json"]
    # A client made without a Shijhon's own resolver never reaches it.
    async with policy_client(Reach.PUBLIC, timeout=0.5, resolver=unknown) as http:
        with pytest.raises(httpx.ConnectError):
            await http.get(f"{ADDRESS}/manifest.json")


async def test_nothing_is_answered_while_no_add_on_in_the_list_is_there() -> None:
    asked: list[str] = []
    listed = [False]
    served = served_here(asked, listed)
    async with policy_client(Reach.PUBLIC, timeout=0.5, resolver=served) as http:
        with pytest.raises(httpx.ConnectError):
            await http.get(f"{ADDRESS}/manifest.json")
        listed[0] = True
        assert (await http.get(f"{ADDRESS}/manifest.json")).status_code == 200
    assert asked == ["/manifest.json"]


async def test_a_redirect_from_another_address_never_reaches_it() -> None:
    asked: list[str] = []
    served = served_here(asked, [True])

    def elsewhere(request: httpx.Request) -> httpx.Response:  # an ordinary add-on's link
        return httpx.Response(302, headers={"location": f"{ADDRESS}/manifest.json"})

    routed = inprocess.Routed(httpx.MockTransport(elsewhere), served)
    async with httpx.AsyncClient(transport=routed, follow_redirects=True) as http:
        with pytest.raises(httpx.ConnectError):
            await http.get("https://addon.example.test/stream/1")
        # The add-on's own address, asked for itself, is answered.
        assert (await http.get(f"{ADDRESS}/manifest.json")).status_code == 200
    assert asked == ["/manifest.json"]


async def test_each_shijhon_s_clients_reach_its_own_add_ons() -> None:
    first: list[str] = []
    second: list[str] = []
    one, two = served_here(first, [True]), served_here(second, [True])
    for served in (one, two):
        async with policy_client(Reach.PUBLIC, timeout=0.5, resolver=served) as http:
            await http.get(f"{ADDRESS}/manifest.json")
    assert first == ["/manifest.json"] and second == ["/manifest.json"]
    assert isinstance(policy_client(Reach.PUBLIC)._transport, PolicyTransport)  # type: ignore[attr-defined]


async def test_a_path_served_open_is_answered_before_an_add_on_is_there() -> None:
    asked: list[str] = []
    served = inprocess.Served(unknown)

    async def unlisted() -> bool:
        return False

    served.serve(ADDRESS, app(asked), listed=unlisted, open=frozenset({"/manifest.json"}))
    async with policy_client(Reach.PUBLIC, timeout=0.5, resolver=served) as http:
        assert (await http.get(f"{ADDRESS}/manifest.json?x=1")).status_code == 200
        for refused in (http.get(f"{ADDRESS}/slow"), http.post(f"{ADDRESS}/manifest.json")):
            with pytest.raises(httpx.ConnectError):
                await refused
    assert asked == ["/manifest.json"]

    def elsewhere(request: httpx.Request) -> httpx.Response:  # still never by a redirect
        return httpx.Response(302, headers={"location": f"{ADDRESS}/manifest.json"})

    routed = inprocess.Routed(httpx.MockTransport(elsewhere), served)
    async with httpx.AsyncClient(transport=routed, follow_redirects=True) as http:
        with pytest.raises(httpx.ConnectError):
            await http.get("https://addon.example.test/manifest.json")
    assert asked == ["/manifest.json"]

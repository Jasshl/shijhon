"""``[server] path_prefix``: what counts as a prefix, which requests are under it, where
Navidrome's redirects lead, and what startup says when Navidrome's own path is another."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from shijhon.collection.query_index import SetupRequired
from shijhon.config import NavidromeSettings, ServerSettings
from shijhon.dashboard.core import own_page
from shijhon.proxy.app import ProxyApp
from shijhon.proxy.forwarding import prefix_notes
from shijhon.proxy.prefix import cookie_moved, under_prefix
from shijhon.proxy.upstream import Upstream


@pytest.mark.parametrize(
    ("given", "kept"),
    [
        ("", ""),
        ("/", ""),
        ("/music", "/music"),
        ("/music/", "/music"),
        ("/a/b-c_d~e.f", "/a/b-c_d~e.f"),
    ],
)
def test_a_prefix_is_kept_without_its_last_slash(given: str, kept: str) -> None:
    assert ServerSettings(path_prefix=given).path_prefix == kept


@pytest.mark.parametrize(
    "given",
    [
        "music",  # no slash at its beginning
        "/music//x",
        "/..",
        "/music/../x",
        "/.well-known",
        "/mu sic",
        "/mu%73ic",  # an escape: a second spelling of a path
        "/müsic",
        "/music?x=1",
        "/music#x",
        "//host/music",
        "/music\\x",
        "/music;v=1",
    ],
)
def test_a_prefix_with_more_than_one_spelling_is_refused(given: str) -> None:
    with pytest.raises(ValidationError):
        ServerSettings(path_prefix=given)


def test_navidrome_s_address_may_carry_its_base_url_and_nothing_else() -> None:
    assert NavidromeSettings(url="http://nd:4533/music/").url == "http://nd:4533/music"
    assert NavidromeSettings(url="http://nd:4533/").url == "http://nd:4533"
    for bad in (
        "http://nd:4533/a b",
        "http://nd:4533/x?y=1",
        "http://nd:4533/x#y",
        "http://nd/%2e%2e",
    ):
        with pytest.raises(ValidationError):
            NavidromeSettings(url=bad)


def scope(path: str, raw: bytes | None = None) -> dict[str, Any]:
    return {"type": "http", "method": "GET", "path": path, "raw_path": raw or path.encode()}


def test_a_request_is_under_the_prefix_only_spelled_as_the_prefix_is() -> None:
    inner = under_prefix("/music", scope("/music/rest/ping"))
    assert inner is not None and (inner["path"], inner["raw_path"]) == ("/rest/ping", b"/rest/ping")
    # What follows the prefix keeps its own escapes, in the raw path.
    inner = under_prefix("/music", scope("/music/rest/stream", b"/music/rest/%73tream"))
    assert inner is not None and inner["raw_path"] == b"/rest/%73tream"
    bare = under_prefix("/music", scope("/music"))
    assert bare is not None and (bare["path"], bare["raw_path"]) == ("/", b"/")
    for path, raw in (
        ("/rest/ping", None),
        ("/musical/rest/ping", None),
        ("/music/rest/ping", b"/%6Dusic/rest/ping"),  # decoded to the prefix by the server
        ("/music/rest/ping", b"/music%2Frest/ping"),
        ("/", None),
        ("/Music/rest/ping", None),
    ):
        assert under_prefix("/music", scope(path, raw)) is None, (path, raw)


async def relocated(public: str, navidrome: str, location: bytes) -> bytes:
    upstream = Upstream("http://navidrome.invalid" + navidrome)
    try:
        proxy = ProxyApp(upstream, None, prefix=public, navidrome_prefix=navidrome)  # type: ignore[arg-type]
        sent: list[Any] = []

        async def send(message: Any) -> None:
            sent.append(message)

        await proxy._relocated(send)(
            {"type": "http.response.start", "status": 302, "headers": [(b"Location", location)]}
        )
        return bytes(dict(sent[0]["headers"])[b"Location"])
    finally:
        await upstream.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("public", "navidrome", "location", "expected"),
    [
        ("/music", "/music", b"/music/app/", b"/music/app/"),  # the same path: as it came
        ("", "", b"/app/", b"/app/"),
        ("/music", "", b"/app/", b"/music/app/"),
        ("", "/nd", b"/nd/app/", b"/app/"),
        ("/music", "/nd", b"/nd/app/", b"/music/app/"),
        ("/music", "/nd", b"/nd", b"/music"),
        # A local path that is not under Navidrome's own mount: the public mount itself,
        # never a path beside it.
        ("/music", "/nd", b"/ndx/app/", b"/music"),
        ("/music", "/nd", b"/elsewhere", b"/music"),
        ("", "/nd", b"/elsewhere", b"/"),
        # Query and fragment are kept; the bare mount with a query.
        ("", "/nd", b"/nd?x=1", b"/?x=1"),
        ("/music", "/nd", b"/nd?x=1#f", b"/music?x=1#f"),
        ("/music", "/nd", b"/nd/app/?a=//b#/..", b"/music/app/?a=//b#/.."),
        # Stripping Navidrome's mount must not leave a network-path reference, nor a path
        # a browser resolves elsewhere: those lead to the public mount itself.
        ("", "/nd", b"/nd//evil.example/x", b"/"),
        ("/music", "/nd", b"/nd/../x", b"/music"),
        ("/music", "/nd", b"/nd/./x", b"/music"),
        ("/music", "/nd", b"/nd/%2e%2e/x", b"/music"),
        ("/music", "/nd", b"/nd/%2E./x", b"/music"),
        ("/music", "/nd", b"/nd/x%2f..%2fy", b"/music"),
        ("/music", "/nd", b"/nd/x%5c..", b"/music"),
        ("/music", "/nd", b"/nd/a\\b", b"/music"),
        # Not a local path: passed on as it came.
        ("/music", "/nd", b"https://example.invalid/nd/app/", b"https://example.invalid/nd/app/"),
        ("/music", "/nd", b"//example.invalid/nd/app/", b"//example.invalid/nd/app/"),
        ("/music", "", b"//example.invalid/app/", b"//example.invalid/app/"),
        ("/music", "/nd", b"app/", b"app/"),
    ],
)
async def test_navidrome_s_redirects_lead_under_the_public_path(
    public: str, navidrome: str, location: bytes, expected: bytes
) -> None:
    assert await relocated(public, navidrome, location) == expected


def test_startup_notes_two_different_paths() -> None:
    assert prefix_notes({"ShareURL": ""}, "/music", "/music") == []
    assert prefix_notes(None, "", "") == []
    both = prefix_notes({"ShareURL": ""}, "/music", "/nd")
    assert len(both) == 2 and "web interface" in both[0] and "ShareURL" in both[1]
    assert "/music" in both[1] and "/nd" in both[1]
    # Navidrome's ShareURL at the public path: only the web interface is to be said.
    assert len(prefix_notes({"ShareURL": "https://example.invalid/music"}, "/music", "/nd")) == 1
    assert len(prefix_notes({"ShareURL": "https://example.invalid/nd"}, "/music", "/nd")) == 2
    assert len(prefix_notes(False, "/music", "")) == 2  # its configuration is not shown
    assert len(prefix_notes({"ShareURL": "https://example.invalid"}, "", "/nd")) == 1


def test_the_sign_in_hint_names_the_dashboard_at_its_public_path() -> None:
    hint = SetupRequired().text("/music/shijhon")
    assert "/music/shijhon/sign-in?next=/music/shijhon/collection" in hint
    assert "/shijhon/sign-in?next=/shijhon/collection" in str(SetupRequired())
    assert SetupRequired("The library is being prepared.").text("/music/shijhon") == (
        "The library is being prepared."
    )


@pytest.mark.parametrize(
    ("public", "navidrome", "cookie", "expected"),
    [
        (
            "/music",
            "/nd",
            b"nd-player-1=x; Path=/nd; HttpOnly; Max-Age=60",
            b"nd-player-1=x; Path=/music; HttpOnly; Max-Age=60",
        ),
        (
            "/music",
            "/nd",
            b"a=1; Path=/nd/rest; SameSite=Lax",
            b"a=1; Path=/music/rest; SameSite=Lax",
        ),
        ("/music", "", b"a=1; Path=/; HttpOnly", b"a=1; Path=/music; HttpOnly"),
        ("", "/nd", b"a=1; Path=/nd; HttpOnly", b"a=1; Path=/; HttpOnly"),
        # Not under Navidrome's mount, or the cookie's own value: as it came.
        ("/music", "/nd", b"a=1; path=/other", b"a=1; path=/other"),
        ("/music", "/nd", b"Path=/nd; Path=/nd/", b"Path=/nd; Path=/music"),
        ("/music", "/music", b"a=1; Path=/music", b"a=1; Path=/music"),
    ],
)
def test_navidrome_s_player_cookie_follows_the_public_mount(
    public: str, navidrome: str, cookie: bytes, expected: bytes
) -> None:
    assert cookie_moved(cookie, navidrome.encode(), public.encode()) == expected


@pytest.mark.parametrize(
    "target",
    [
        "/music/shijhon/diagnostics",
        "/music/shijhon/diagnostics?x=1#a",
        "/music/shijhon/collection?view=saved&next=//evil",
    ],
)
def test_a_return_page_of_the_dashboard_is_kept(target: str) -> None:
    assert own_page("/music/shijhon", target) == target


@pytest.mark.parametrize(
    "target",
    [
        "",
        "/shijhon/diagnostics",
        "/music/shijhon",
        "/music/shijhonx/diagnostics",
        "/music/shijhon//evil.example",
        "/music/shijhon/../other",
        "/music/shijhon/../../other/page",
        "/music/shijhon/./../other",
        "/music/shijhon/%2e%2e/other",
        "/music/shijhon/%2E%2E/other",
        "/music/shijhon/.%2e/other",
        "/music/shijhon/x%2f..%2f..%2fother",
        "/music/shijhon/x%5c..",
        "/music/shijhon/a\\..\\..\\other",
        "/music/shijhon/a b",
        "/music/shijhon/\u00e9",
        "https://evil.example/music/shijhon/",
        "//evil.example/music/shijhon/",
    ],
)
def test_a_return_page_that_could_lead_elsewhere_is_refused(target: str) -> None:
    assert own_page("/music/shijhon", target) is None


@pytest.mark.parametrize("given", ["//", "///", "/music//", "/music///"])
def test_more_than_one_slash_at_the_end_of_a_prefix_is_refused(given: str) -> None:
    with pytest.raises(ValidationError):
        ServerSettings(path_prefix=given)


@pytest.mark.parametrize("prefix", ["", "/music"])
@pytest.mark.parametrize(("trusted", "scheme"), [(True, "https"), (False, "http")])
def test_a_forwarded_scheme_counts_only_from_a_trusted_proxy(
    prefix: str, trusted: bool, scheme: str
) -> None:
    """The scheme a mounted application builds its own addresses with: https behind a
    trusted TLS proxy that says so, the connection's own for anyone else - with and
    without a prefix."""
    from shijhon.proxy.prefix import mounted

    path = prefix + "/shijhon"
    asked = {
        "type": "http",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "client": ("192.0.2.7", 5000),
        "headers": [(b"x-forwarded-proto", b"https")],
    }
    inner = under_prefix(prefix, asked) if prefix else asked
    assert inner is not None
    seen = mounted(inner, lambda peer: trusted and peer == "192.0.2.7")
    assert seen["scheme"] == scheme
    assert seen["path"] == path and seen.get("root_path", "") == prefix
    assert mounted(inner)["scheme"] == "http"  # (no trust given: none)


@pytest.mark.parametrize(("prefix", "path"), [("", "/health"), ("/music", "/music/health")])
def test_the_health_probe_asks_under_the_prefix_once(prefix: str, path: str) -> None:
    """The address shijhon check, the Compose health check and setup ask: the prefix once,
    in front of the bare route Shijhon matches after taking it off."""
    from shijhon.health import probe_url

    server = ServerSettings(host="0.0.0.0", port=8765, path_prefix=prefix)  # noqa: S104
    assert probe_url(server) == f"http://127.0.0.1:8765{path}"

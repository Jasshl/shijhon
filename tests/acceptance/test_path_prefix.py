"""Shijhon under a path of its public address, behind a real reverse proxy.

``[server] path_prefix`` is Shijhon's public path; Navidrome's own ``BaseURL`` is the
path of ``[navidrome] url``. A reverse proxy on a real socket (``tests/harness/
reverse_proxy.py``) passes requests on with their path as it came, keeps the ``Host``
header and shares its host with another application under another path. Navidrome runs
with a ``BaseURL``: the same path as Shijhon's in the first world, another in the second.

Through the proxy: the Subsonic API with its login styles, formats and escaped paths,
audio with ranges, covers, catalog results and their audio, Navidrome's web interface
and native API, shares, the dashboard (links, assets, redirects, cookies, forms), sign-in
and agent access with its OAuth metadata. What is not under the prefix is answered by
Shijhon itself and never reaches Navidrome.

Security: the dashboard's cookies are for its own path only and do not reach the other
application; the page after sign-in must be a dashboard page under the prefix; a
cross-site form and a form without its token are refused as at the root.
"""

from __future__ import annotations

import html
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from shijhon.navidrome.checks import StartupChecks
from shijhon.navidrome.client import NavidromeService
from tests.acceptance.test_C_paths import raw_request
from tests.conftest import NavidromeFactory
from tests.harness.agents import call_tool, connect_agent
from tests.harness.collection import prepare_collection
from tests.harness.dashboard import Browser, forms
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.fake_addon import FakeTrack
from tests.harness.library import Album, Track, write_album
from tests.harness.logs import collected
from tests.harness.navidrome import ADMIN_PASSWORD, ADMIN_USER, NavidromeInstance, wanted_version
from tests.harness.replay import Replay, fixture
from tests.harness.reverse_proxy import ReverseProxy
from tests.harness.running import RunningServer
from tests.harness.subsonic import SubsonicClient

PREFIX = "/music"
OTHER = "/other"  # another application on the same host
ARTIST = "Oren Garrow"
TERM = ARTIST.lower()
OWNED = [
    Album(ARTIST, "Hollow 2", (Track("One", 1), Track("Two", 2)), cover_file=True),
    Album(ARTIST, "Open Lanterns", (Track("Open Lanterns", 1, isrc="ZZSHJ0000228"),)),
]
CATALOG_ALBUM = "sh.al.demo.900000296"  # the catalog's "Iron Wolves"


class OtherApp:
    """Another application behind the same proxy: it answers with the ``Cookie`` header it
    got, and what it was asked for."""

    def __init__(self) -> None:
        self.cookies: list[str] = []

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        headers = dict(scope["headers"])
        self.cookies.append(headers.get(b"cookie", b"").decode())
        body = (scope["path"] + "\n" + self.cookies[-1]).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/plain")],
            }
        )
        await send({"type": "http.response.body", "body": body})


@dataclass
class Site:
    """One host behind the proxy: Shijhon under ``PREFIX``, another application beside."""

    world: DeliveryWorld
    proxy: ReverseProxy
    address: str  # the proxy's: the public address
    other: OtherApp

    @property
    def base(self) -> str:
        return self.address + PREFIX

    def client(self, **kwargs: Any) -> SubsonicClient:
        return SubsonicClient(self.base, ADMIN_USER, ADMIN_PASSWORD, **kwargs)

    def navidrome(self, **kwargs: Any) -> SubsonicClient:
        return self.world.nd.client(**kwargs)  # at Navidrome's own address and path

    def browser(self) -> Browser:
        return Browser(self.address, prefix=PREFIX)


def site(
    navidrome_factory: NavidromeFactory,
    tmp: Any,
    base_path: str,
    *,
    env: dict[str, str | None] | None = None,
) -> Iterator[Site]:
    """Navidrome under ``base_path``, Shijhon under ``PREFIX`` in front of it, the proxy in
    front of Shijhon."""
    other = OtherApp()
    other_server = RunningServer(other, lifespan="off")
    proxy = ReverseProxy({}, proto="http")
    front = RunningServer(proxy)
    settings = {"ND_BASEURL": base_path or None, "ND_ENABLESHARING": "true", **(env or {})}
    if settings.get("ND_SHAREURL") == "public":
        settings["ND_SHAREURL"] = front.base_url + PREFIX
    nd = navidrome_factory(settings)
    for album in OWNED:
        write_album(nd.music, album)
    nd.scan(full=True)
    nd.wait_artwork()
    replay = Replay()
    replay.aliases[TERM] = str(fixture("search-single-vs-album")["params"]["term"])
    other_server.start()
    try:
        with delivery_world(
            nd,
            tmp,
            catalog=replay.catalog(),
            agents=True,
            public_url=front.base_url,
            server={"path_prefix": PREFIX, "trusted_proxies": ["127.0.0.0/8"]},
        ) as world:
            proxy.routes = [
                (PREFIX, world.server.base_url),
                ("/.well-known", world.server.base_url),
                (OTHER, other_server.base_url),
            ]
            front.start()
            try:
                world.app.dashboard.attempts.limit = 1000  # (many sign-ins from one address)
                prepare_collection(nd, world.server, prefix=PREFIX)
                yield Site(world, proxy, front.base_url, other)
            finally:
                front.stop()
    finally:
        other_server.stop()


@pytest.fixture(scope="module")
def same(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[Site]:
    """Navidrome's ``BaseURL`` is Shijhon's prefix."""
    yield from site(navidrome_factory, tmp_path_factory.mktemp("prefix-same"), PREFIX)


@pytest.fixture(scope="module")
def different(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[Site]:
    """Navidrome under another path, its ``ShareURL`` the public address."""
    with collected("shijhon.proxy.forwarding") as lines:
        found = site(
            navidrome_factory,
            tmp_path_factory.mktemp("prefix-different"),
            "/nd",
            env={"ND_SHAREURL": "public"},
        )
        made = next(found)
        made.world.dns["startup-lines"] = "\n".join(lines)  # (kept for its test)
        yield made
        next(found, None)


# --- the Subsonic API -----------------------------------------------------------------------


def test_the_api_answers_under_the_prefix_in_every_login_style_and_format(same: Site) -> None:
    for auth in ("token", "password", "hex"):
        client = same.client(auth=auth)  # type: ignore[arg-type]
        assert client.ok("ping")["serverVersion"].startswith(wanted_version())
        assert client.request("ping", fmt="xml").text.startswith("<subsonic-response")
        assert client.request("ping", view_suffix=True).json()["subsonic-response"]["status"] == (
            "ok"
        )
        posted = client.request("getArtists", http_method="POST").json()
        assert posted["subsonic-response"]["artists"]["index"]
        client.close()
    wrong = SubsonicClient(same.base, ADMIN_USER, "not-the-password")
    assert wrong.error_code("ping") == 40
    wrong.close()


def test_lists_search_and_catalog_results_are_those_at_navidrome_s_own_path(same: Site) -> None:
    client, direct = same.client(), same.navidrome()
    own = direct.ok("getAlbumList2", {"type": "alphabeticalByName"})["albumList2"]["album"]
    listed = client.ok("getAlbumList2", {"type": "alphabeticalByName"})["albumList2"]["album"]
    assert [a["id"] for a in listed] == [a["id"] for a in own]
    found = client.ok("search3", {"query": TERM})["searchResult3"]
    assert CATALOG_ALBUM in [a["id"] for a in found["album"]]
    folders = client.ok("search2", {"query": TERM})["searchResult2"]
    assert CATALOG_ALBUM in [a["id"] for a in folders["album"]]
    album = client.ok("getAlbum", {"id": CATALOG_ALBUM})["album"]
    assert album["songCount"] == len(album["song"]) == 13
    client.close()
    direct.close()


def test_audio_and_covers_with_ranges(same: Site) -> None:
    client, direct = same.client(), same.navidrome()
    song = direct.ok("search3", {"query": "hollow"})["searchResult3"]["song"][0]
    whole = client.request("stream", {"id": song["id"]})
    assert (
        whole.status_code == 200
        and whole.content == direct.request("stream", {"id": song["id"]}).content
    )
    part = client.request("stream", {"id": song["id"]}, headers={"range": "bytes=100-199"})
    assert part.status_code == 206 and part.content == whole.content[100:200]
    assert part.headers["content-range"] == f"bytes 100-199/{len(whole.content)}"
    head = client.request("stream", {"id": song["id"]}, http_method="HEAD")
    assert head.status_code == 200 and head.content == b""
    cover = client.request("getCoverArt", {"id": song["coverArt"], "size": 64})
    theirs = direct.request("getCoverArt", {"id": song["coverArt"], "size": 64})
    assert cover.status_code == 200 and cover.content == theirs.content
    # A catalog album's cover, and a catalog song's audio from an add-on, with a range.
    album = client.ok("getAlbum", {"id": CATALOG_ALBUM})["album"]
    art = client.request("getCoverArt", {"id": album["coverArt"]})
    assert art.status_code == 200 and art.headers["content-type"].startswith("image/")
    track = next(s for s in album["song"] if s["isrc"])
    addon = same.world.addon("Prefix source")
    same.world.add_source(addon)
    addon.add(FakeTrack(isrc=track["isrc"][0], audio=same.world.audio("prefix-song")))
    played = client.request("stream", {"id": track["id"]})
    assert played.status_code == 200 and played.content[:4] == b"fLaC"
    piece = client.request("stream", {"id": track["id"]}, headers={"range": "bytes=10-19"})
    assert piece.status_code == 206 and piece.content == played.content[10:20]
    client.close()
    direct.close()


def test_escaped_and_ambiguous_paths_are_treated_as_at_the_root(same: Site) -> None:
    http = httpx.Client()
    auth = dict(same.client().auth_params())
    nd = same.world.nd
    # An escaped letter in the method: Navidrome's own answer to that spelling.
    ours = http.get(f"{same.base}/rest/%70ing", params=auth)
    theirs = http.get(f"{nd.base_url}/rest/%70ing", params=auth)
    assert (ours.status_code, ours.content) == (theirs.status_code, theirs.content)
    assert ("GET", f"{PREFIX}/rest/%70ing") in [(m, t.split("?")[0]) for m, t in same.proxy.seen]
    http.close()
    # Dot segments, plain or escaped, are refused before anything is asked: sent to
    # Shijhon as they are (a proxy may pass them on, or resolve them first).
    shijhon = same.world.server.base_url
    pings = same.world.app.checker.pings
    for path in (
        "/rest/../rest/ping",
        "/rest/%2e%2e/rest/ping",
        "/rest/./ping",
        "/../rest/ping",
        "/../music/rest/ping",
        "/shijhon/x/../../rest/ping",
    ):
        answer = raw_request(shijhon, PREFIX + path, list(auth.items()))
        assert answer.status_code == 400 and answer.content == b"Ambiguous request path\n", path
    assert same.world.app.checker.pings == pings


def test_health_answers_under_the_prefix_and_not_beside_it(same: Site) -> None:
    """``<prefix>/health`` is Shijhon's health answer (through the proxy, GET and HEAD, as
    the Compose check asks it); the bare ``/health`` of a prefixed install is Shijhon's own
    "not found", and so is the prefixed one asked as ``/health`` behind the prefix twice."""
    from shijhon.health import probe_url

    http = httpx.Client()
    try:
        answer = http.get(f"{same.base}/health")
        assert answer.status_code in (200, 503) and answer.headers["content-type"].startswith(
            "application/json"
        )
        head = http.head(f"{same.base}/health")
        assert head.status_code == answer.status_code and head.content == b""
        shijhon = same.world.server.base_url
        assert http.get(f"{shijhon}/health").status_code == 404
        assert http.get(f"{shijhon}{PREFIX}/health").status_code == answer.status_code
        settings = same.world.app.configured.server
        assert probe_url(settings).endswith(f"{PREFIX}/health")
    finally:
        http.close()


def test_the_compose_health_check_reaches_shijhon_under_the_prefix(
    same: Site, tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """The Compose health check's own command, with a configuration that names the
    prefix, reads Shijhon's health answer (not a foreign one); without the prefix, the
    same Shijhon's "not found" is no health answer."""
    from shijhon import health

    port = urlsplit(same.world.server.base_url).port
    for prefix, kind in ((PREFIX, ("ready", "not ready", "starting")), ("", ("foreign",))):
        config = tmp_path / f"shijhon{prefix.replace('/', '-')}.toml"
        config.write_text(
            f'[server]\nhost = "127.0.0.1"\nport = {port}\npath_prefix = "{prefix}"\n'
        )
        health.main(["--config", str(config)])
        said = capsys.readouterr().out.strip()
        assert said.removeprefix("shijhon health: ") in kind, (prefix, said)


def test_what_is_not_under_the_prefix_is_shijhon_s_own_not_found(same: Site) -> None:
    """Asked of Shijhon directly, as a proxy sending everything on would: nothing outside
    the prefix reaches a handler or Navidrome - also not the prefix spelled with an escape,
    which a server decodes to the same path, nor one reached through dot segments."""
    shijhon = same.world.server.base_url
    auth = same.client().auth_params()
    pings = same.world.app.checker.pings
    for path in (
        "/rest/ping",
        "/shijhon/",
        "/shijhon/mcp",
        "/app/",
        "/musical/rest/ping",
        "/%6Dusic/rest/ping",
        "/music%2Frest/ping",
        "/x/../music/rest/ping",
        "/",
    ):
        for method in ("GET", "HEAD", "POST"):
            answer = raw_request(shijhon, path, auth, method=method)
            assert answer.status_code == 404, (path, method)
            said = f"Not found: Shijhon is under {PREFIX}/ at this address\n".encode()
            assert answer.content == (b"" if method == "HEAD" else said), (path, method)
    assert same.world.app.checker.pings == pings  # no credentials were looked at


# --- Navidrome's own pages --------------------------------------------------------------------


def test_navidrome_s_web_interface_native_api_and_shares(same: Site) -> None:
    http = httpx.Client(follow_redirects=False)
    for path in ("", "/"):
        root = http.get(same.base + path)
        assert root.status_code == 302 and root.headers["location"] == f"{PREFIX}/app/"
    page = http.get(f"{same.base}/app/")
    assert page.status_code == 200 and f'\\"baseURL\\":\\"{PREFIX}\\"' in page.text
    assert '<script src="shijhon-library.js"></script>' in page.text
    script = http.get(f"{same.base}/app/shijhon-library.js")
    assert script.status_code == 200 and "restReads" in script.text
    login = http.post(
        f"{same.base}/auth/login", json={"username": ADMIN_USER, "password": ADMIN_PASSWORD}
    )
    token = login.json()["token"]
    albums = http.get(f"{same.base}/api/album", headers={"x-nd-authorization": f"Bearer {token}"})
    assert albums.status_code == 200 and len(albums.json()) == len(OWNED)
    client = same.client(headers={"host": urlsplit(same.address).netloc})
    song = client.ok("search3", {"query": "hollow"})["searchResult3"]["song"][0]
    share = client.ok("createShare", {"id": song["id"]})["shares"]["share"][0]
    assert share["url"].startswith(f"{same.base}/share/")  # the public address
    shared = http.get(share["url"])
    assert shared.status_code == 200 and "text/html" in shared.headers["content-type"]
    client.close()
    http.close()


# --- the dashboard ----------------------------------------------------------------------------

LINK = re.compile(r'(?:href|src|action)="([^"]*)"')


def test_installation_stays_inside_the_dashboard_and_needs_no_session(same: Site) -> None:
    browser = same.browser()
    path = f"{PREFIX}/shijhon"
    try:
        login = browser.get("sign-in")
        assert f'rel="manifest" href="{path}/manifest.webmanifest"' in login.text
        assert "manifest-src 'self'" in login.headers["content-security-policy"]
        response = browser.get("manifest.webmanifest")
        assert response.headers["content-type"] == "application/manifest+json"
        manifest = response.json()
        assert manifest["id"] == manifest["scope"] == path + "/"
        assert manifest["start_url"] == path + "/home"
        assert manifest["display"] == "standalone"
        assert {icon["sizes"] for icon in manifest["icons"]} == {"192x192", "512x512"}
        for icon in manifest["icons"]:
            assert icon["src"].startswith(path + "/static/")
            png = browser.get(icon["src"])
            assert png.headers["content-type"] == "image/png"
            assert png.content.startswith(b"\x89PNG")
            size = int(icon["sizes"].split("x")[0])
            assert png.content[16:24] == size.to_bytes(4, "big") * 2
        assert browser.get("static/shijhon-180.png").status_code == 200
        worker = browser.get("worker.js")
        assert worker.headers["content-type"].startswith("text/javascript")
        assert "set-cookie" not in worker.headers
        assert browser.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
        home = browser.get("home")
        assert "worker-src 'self'" in home.headers["content-security-policy"]
        assert home.headers["cache-control"] == "no-store"
        assert browser.get("worker.js").content == worker.content
        assert browser.get("manifest.webmanifest").json() == manifest
    finally:
        browser.close()


def test_the_dashboard_s_links_redirects_and_assets_are_under_the_prefix(same: Site) -> None:
    browser = same.browser()
    try:
        first = browser.get("collection")
        assert first.status_code == 303
        assert first.headers["location"] == (
            f"{PREFIX}/shijhon/sign-in?next={PREFIX}/shijhon/collection"
        )
        assert browser.sign_in(ADMIN_USER, ADMIN_PASSWORD).headers["location"] == (
            f"{PREFIX}/shijhon/home"
        )
        home = browser.get("")
        assert home.status_code in (303, 307) and home.headers["location"].startswith(
            f"{PREFIX}/shijhon/"
        )
        for page in (
            "home",
            "addons",
            "collection",
            "playlists",
            "diagnostics",
            "agent-access",
            "appearance",
            "collection/credits",
            f"collection/catalog?q={TERM}",
        ):
            answer = browser.get(page)
            assert answer.status_code == 200, page
            links = LINK.findall(answer.text)
            assert links, page
            for link in links:
                local = link.startswith("/") and not link.startswith("//")
                assert not local or link.startswith(PREFIX + "/"), (page, link)
            assert f'href="{PREFIX}/shijhon/static/shijhon.css"' in answer.text
        assert f'href="{PREFIX}/app/"' in browser.get("collection").text
        assert browser.get("static/shijhon.css").status_code == 200
        agent = browser.get("agent-access").text
        assert f"{same.base}/shijhon/mcp" in agent  # the address agents are given
        # Collection's catalog search: its results open under the prefix, and adding an
        # album comes back there with how it went.
        found = browser.get(f"collection/catalog?q={TERM}").text
        opened = re.findall(
            rf'href="({PREFIX}/shijhon/collection/catalog\?[^"]*album=[^"]+)"', found
        )
        assert opened, "no album link under the prefix"
        album = browser.get(html.unescape(opened[0]).removeprefix(PREFIX + "/shijhon/"))
        form = forms(album.text)[f"{PREFIX}/shijhon/collection/catalog/add"]
        added = browser.post("collection/catalog/add", form)
        assert added.status_code == 303
        assert added.headers["location"].startswith(f"{PREFIX}/shijhon/collection/catalog?")
        result = browser.get(added.headers["location"].removeprefix(PREFIX + "/shijhon/"))
        assert result.status_code == 200 and 'id="catalog-added"' in result.text
        assert f'href="{PREFIX}/shijhon/collection/credits"' in browser.get("collection").text
        # A form posts and comes back under the prefix.
        saved = browser.submit("appearance", {})
        assert saved.status_code == 303 and saved.headers["location"].startswith(
            f"{PREFIX}/shijhon/"
        )
    finally:
        browser.close()


def cookie(response: httpx.Response, name: str) -> str:
    [found] = [
        value
        for key, value in response.headers.multi_items()
        if key == "set-cookie" and value.startswith(name + "=") and "Max-Age=0" not in value
    ]
    return found


def test_the_framework_s_own_redirects_stay_under_the_prefix(same: Site) -> None:
    """The dashboard's router adds a missing slash (or removes one) with a redirect it
    builds itself: under the public prefix, and with the scheme the proxy was reached
    with. The resolved address stays under the prefix."""
    http = httpx.Client(follow_redirects=False)
    try:
        for proto in ("http", "https"):
            same.proxy.proto = proto
            for path in ("/shijhon", "/shijhon/sign-in/", "/shijhon/static"):
                answer = http.get(same.base + path)
                assert answer.status_code in (307, 308), (path, answer.status_code)
                where = urlsplit(
                    httpx.URL(same.base + path).join(answer.headers["location"]).__str__()
                )
                assert where.path.startswith(PREFIX + "/shijhon"), (path, where)
                assert where.scheme == proto, (path, where)
            # The agent router (registration, its static files): any redirect it makes
            # stays under the prefix as well.
            for path in ("/shijhon/agents", "/shijhon/agents/static", "/shijhon/agents/register/"):
                answer = http.get(same.base + path)
                if answer.is_redirect:
                    where = httpx.URL(same.base + path).join(answer.headers["location"])
                    assert where.path.startswith(PREFIX + "/shijhon/"), (path, where)
                    assert where.scheme == proto, (path, where)
            # A form route keeps the method of a redirect (307): it stays under the prefix.
            posted = http.post(same.base + "/shijhon/sign-in/", data={"x": "1"})
            if posted.status_code in (307, 308):
                assert urlsplit(posted.headers["location"]).path.startswith(PREFIX + "/shijhon/")
        # What follows still answers.
        assert http.get(f"{same.base}/shijhon/static/shijhon.css").status_code == 200
        assert http.get(f"{same.base}/shijhon/sign-in").status_code == 200
    finally:
        same.proxy.proto = "http"
        http.close()


def test_diagnostics_gives_apps_the_address_with_the_prefix(same: Site) -> None:
    """The address Diagnostics says to enter in apps is the public one, with the prefix,
    and an https one behind a TLS proxy."""
    netloc = urlsplit(same.address).netloc
    browser = same.browser()  # (signed in over plain HTTP: its cookie is not Secure)
    try:
        assert browser.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
        for proto in ("http", "https"):
            same.proxy.proto = proto
            page = browser.get("diagnostics").text
            assert f"<code>{proto}://{netloc}{PREFIX}</code>" in page, proto
    finally:
        same.proxy.proto = "http"
        browser.close()


def test_the_dashboard_s_cookies_are_for_its_own_path(same: Site) -> None:
    browser = same.browser()
    try:
        page = browser.get("sign-in")
        signin = next(v for k, v in page.headers.multi_items() if k == "set-cookie")
        assert f"Path={PREFIX}/shijhon" in signin and "HttpOnly" in signin
        assert "SameSite=strict" in signin and "Secure" not in signin  # (plain HTTP here)
        signed = browser.sign_in(ADMIN_USER, ADMIN_PASSWORD)
        session = next(
            v
            for k, v in signed.headers.multi_items()
            if k == "set-cookie" and "Max-Age=0" not in v and "expires=Thu, 01 Jan 1970" not in v
        )
        assert f"Path={PREFIX}/shijhon;" in session + ";" and "HttpOnly" in session
        assert "SameSite=lax" in session
        name = session.split("=", 1)[0]
        assert browser.get("collection").status_code == 200  # signed in
        # The other application on this host, and Shijhon's own API, do not get it.
        same.other.cookies.clear()
        assert browser.http.get(f"{OTHER}/page").status_code == 200
        assert browser.http.get(f"{OTHER}{PREFIX}/shijhon/").status_code == 200
        assert same.other.cookies == ["", ""]
        seen = browser.http.build_request("GET", f"{PREFIX}/rest/ping")
        browser.http.cookies.set_cookie_header(seen)
        assert name not in seen.headers.get("cookie", "")
        # Behind a TLS proxy the cookies are marked Secure, as at the root.
        same.proxy.proto = "https"
        secure = Browser(same.address, prefix=PREFIX)
        marked = next(
            v for k, v in secure.get("sign-in").headers.multi_items() if k == "set-cookie"
        )
        secure.close()
        assert "Secure" in marked and f"Path={PREFIX}/shijhon" in marked
    finally:
        same.proxy.proto = "http"
        browser.close()


@pytest.mark.parametrize(
    "target",
    [
        "/shijhon/diagnostics",  # the page without the prefix: not this dashboard's
        "//evil.example/shijhon/",
        "https://evil.example/music/shijhon/",
        f"{PREFIX}/shijhon//evil.example",
        f"{PREFIX}evil/shijhon/diagnostics",
        f"{PREFIX}/shijhon\\evil",
        f"{OTHER}/page",
        f"{PREFIX}/rest/ping",
        # Text under the dashboard that a browser resolves to a sibling path.
        f"{PREFIX}/shijhon/../rest/ping",
        f"{PREFIX}/shijhon/../../other/page",
        f"{PREFIX}/shijhon/%2e%2e/rest/ping",
        f"{PREFIX}/shijhon/.%2E/.%2e/other/page",
        f"{PREFIX}/shijhon/x%2f..%2f..%2fother",
        f"{PREFIX}/shijhon/x%5c..%5c..",
    ],
)
def test_sign_in_leads_only_to_a_dashboard_page_under_the_prefix(same: Site, target: str) -> None:
    browser = same.browser()
    try:
        answer = browser.sign_in(ADMIN_USER, ADMIN_PASSWORD, next=target)
        assert answer.status_code == 303
        assert answer.headers["location"] == f"{PREFIX}/shijhon/home"
        resolved = httpx.URL(same.address + "/x").join(answer.headers["location"])
        assert resolved.path.startswith(f"{PREFIX}/shijhon/")
        wanted = f"{PREFIX}/shijhon/diagnostics"
        again = same.browser()
        assert again.sign_in(ADMIN_USER, ADMIN_PASSWORD, next=wanted).headers["location"] == wanted
        again.close()
    finally:
        browser.close()


def test_forms_are_refused_across_sites_and_without_their_token(same: Site) -> None:
    browser = same.browser()
    try:
        assert browser.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
        form = browser.form("appearance")
        crossed = browser.post("appearance", form, headers={"sec-fetch-site": "cross-site"})
        assert crossed.status_code == 403
        forged = browser.post("appearance", {**form, "csrf": "0" * len(form["csrf"])})
        assert forged.status_code == 403
        assert browser.post("appearance", form).status_code == 303
        out = browser.post("sign-out", {"csrf": form["csrf"]})
        assert out.headers["location"] == f"{PREFIX}/shijhon/sign-in"
        assert browser.get("collection").status_code == 303  # signed out
    finally:
        browser.close()


# --- agent access -----------------------------------------------------------------------------


def test_agents_find_connect_and_call_under_the_prefix(same: Site) -> None:
    http = httpx.Client(follow_redirects=False)
    issuer, resource = f"{same.base}/shijhon/agents", f"{same.base}/shijhon/mcp"
    # The two paths the OAuth standards put at the root of the host, the prefix in them.
    described = http.get(
        f"{same.address}/.well-known/oauth-protected-resource{PREFIX}/shijhon/mcp"
    ).json()
    assert described["resource"] == resource
    assert [s.rstrip("/") for s in described["authorization_servers"]] == [issuer]
    metadata = http.get(
        f"{same.address}/.well-known/oauth-authorization-server{PREFIX}/shijhon/agents"
    ).json()
    assert metadata["issuer"].rstrip("/") == issuer
    for key in ("authorization_endpoint", "token_endpoint", "registration_endpoint"):
        assert metadata[key].startswith(issuer + "/"), key
    # The same documents without the prefix in them are not this installation's.
    for path in (
        "oauth-protected-resource/shijhon/mcp",
        "oauth-authorization-server/shijhon/agents",
    ):
        assert http.get(f"{same.address}/.well-known/{path}").status_code == 404, path
    refused = http.post(resource, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert refused.status_code == 401
    assert (
        f'resource_metadata="{same.address}/.well-known/oauth-protected-resource'
        f'{PREFIX}/shijhon/mcp"'
    ) in refused.headers["www-authenticate"]
    # The whole sign-in: registration, PKCE, consent, the code's exchange, a tool call.
    grant = connect_agent(http, same.base, ADMIN_USER, ADMIN_PASSWORD, "create status library")
    status, answer = call_tool(http, same.base, grant["access_token"], "get_capabilities", {})
    assert status == 200 and answer["ok"] is True
    setup = [v for v in _strings(answer) if "/shijhon/" in v and v.startswith("http")]
    assert all(v.startswith(same.base + "/shijhon/") for v in setup)
    flow = [
        value
        for response in [http.get(_authorize(http, issuer, resource))]
        for key, value in response.headers.multi_items()
        if key == "set-cookie"
    ]
    assert flow and all(f"Path={PREFIX}/shijhon/agents" in value for value in flow)
    http.close()


def _authorize(http: httpx.Client, issuer: str, resource: str) -> str:
    """The sign-in page's address of a new authorization request."""
    registered = http.post(
        issuer + "/register",
        json={
            "client_name": "Cookie check",
            "redirect_uris": ["http://127.0.0.1/callback"],
            "token_endpoint_auth_method": "none",
            "scope": "create",
        },
    ).json()
    answer = http.get(
        issuer + "/authorize",
        params={
            "response_type": "code",
            "client_id": registered["client_id"],
            "redirect_uri": "http://127.0.0.1/callback",
            "scope": "create",
            "state": "s",
            "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
            "code_challenge_method": "S256",
            "resource": resource,
        },
    )
    assert answer.status_code == 302 and answer.headers["location"].startswith(issuer + "/")
    assert parse_qs(urlsplit(answer.headers["location"]).query)["flow"]
    return str(answer.headers["location"])


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return []


# --- Navidrome under another path ---------------------------------------------------------


def test_another_path_at_navidrome_is_mapped(different: Site) -> None:
    client, direct = different.client(), different.navidrome()
    assert different.world.nd.base_url.endswith("/nd")
    assert client.ok("ping")["status"] == "ok"
    song = direct.ok("search3", {"query": "hollow"})["searchResult3"]["song"][0]
    part = client.request("stream", {"id": song["id"]}, headers={"range": "bytes=5-14"})
    assert part.status_code == 206
    assert part.content == direct.request("stream", {"id": song["id"]}).content[5:15]
    assert CATALOG_ALBUM in [
        a["id"] for a in client.ok("search3", {"query": TERM})["searchResult3"]["album"]
    ]
    http = httpx.Client(follow_redirects=False)
    # Navidrome's redirect under its own path leads the client to the public one.
    assert http.get(f"{different.base}/").headers["location"] == f"{PREFIX}/app/"
    browser = different.browser()
    assert browser.sign_in(ADMIN_USER, ADMIN_PASSWORD).headers["location"] == (
        f"{PREFIX}/shijhon/home"
    )
    browser.close()
    client.close()
    direct.close()
    http.close()


def test_with_its_share_address_set_navidrome_s_addresses_are_public(different: Site) -> None:
    client = different.client(headers={"host": "music.test"})
    album = client.ok("search3", {"query": "hollow"})["searchResult3"]["album"][0]
    image = client.ok("getAlbumInfo", {"id": album["id"]})["albumInfo"]["smallImageUrl"]
    assert image.startswith(f"{different.base}/share/img/")  # (Navidrome's ShareURL)
    fetched = httpx.get(image)
    assert fetched.status_code == 200 and fetched.headers["content-type"].startswith("image/")
    client.close()


def test_startup_says_what_two_paths_mean(different: Site) -> None:
    said = different.world.dns["startup-lines"]
    assert "Shijhon is reached under /music and Navidrome under /nd" in said
    assert "ShareURL" not in said  # it is set to the public address: nothing to say


def test_a_navidrome_address_without_its_path_is_named_at_startup(different: Site) -> None:
    """``[navidrome] url`` without Navidrome's ``BaseURL``: Navidrome redirects everything
    to its web interface, and the startup check says under which path it answers."""
    nd: NavidromeInstance = different.world.nd

    async def asked() -> tuple[str | None, str | None]:
        at_root = NavidromeService(nd.origin, ADMIN_USER, ADMIN_PASSWORD)
        right = NavidromeService(nd.base_url, ADMIN_USER, ADMIN_PASSWORD)
        try:
            wrong = await StartupChecks(at_root, None, None, None)._other_path()  # type: ignore[arg-type]
            fine = await StartupChecks(right, None, None, None)._other_path()  # type: ignore[arg-type]
            return wrong, fine
        finally:
            await at_root.aclose()
            await right.aclose()

    assert different.world.server.call(asked) == ("/nd", None)

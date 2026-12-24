"""What every dashboard page shares: sessions, sign-in checks, forms, rendering,
flash notices, and saving settings that wait for a restart.
"""

from __future__ import annotations

import contextlib
import logging
import os
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import SplitResult, parse_qsl, quote, urlsplit

import aiosqlite
import anyio
import httpx
from jinja2 import Environment, PackageLoader, StrictUndefined
from markupsafe import Markup
from starlette.requests import Request
from starlette.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)

from shijhon.access import AccessDenied, AccessService, AccessUnavailable, Principal
from shijhon.config import Settings
from shijhon.dashboard import library, live, sections, status
from shijhon.dashboard.addons import ManifestChecks
from shijhon.dashboard.auth import Attempts, Session, Sessions, same
from shijhon.dashboard.context import legal_context
from shijhon.dashboard.errors import RecentErrors
from shijhon.dashboard.fields import format_number, spoken_unit
from shijhon.dashboard.saved import DEFAULT_ACCENT, SECTIONS, Locked, SavedSettings, effective
from shijhon.dashboard.times import day, hm, recorded, when
from shijhon.delivery import pacing
from shijhon.delivery.addon import NEEDS_SIGN_IN, AddonError
from shijhon.delivery.netpolicy import Resolver, system_resolver
from shijhon.delivery.pacing import AddonPace
from shijhon.delivery.ranges import ByteRange
from shijhon.delivery.sources import StoredSource
from shijhon.locks import KeyedLocks
from shijhon.navidrome import connect
from shijhon.proxy.forwarding import Forwarding
from shijhon.proxy.prefix import plain_path
from shijhon.store import Store
from shijhon.store.skipped import Skipped

if TYPE_CHECKING:
    import aiosqlite

    from shijhon.agents.app import Agents
    from shijhon.app import Services
    from shijhon.proxy.app import ProxyApp
    from shijhon.proxy.apps import ConnectedApps
    from shijhon.readiness import Readiness

log = logging.getLogger(__name__)


PATH = "/shijhon"


SESSION_COOKIE = "shijhon_session"


SIGNIN_COOKIE = "shijhon_signin"


MAX_FORM_BYTES = 64 * 1024


# The sidebar: (heading, ((page, label), ...)). Everyone sees "Music"; administrators
# also see "Server", the installation's settings and health.
MUSIC_NAV = (
    "Music",
    (
        ("home", "Home"),
        ("collection", "Collection"),
        ("playlists", "Playlists"),
        ("downloads", "Downloads"),
        ("discovery", "Discovery"),
    ),
)


NAV = (
    MUSIC_NAV,
    (
        "Server",
        (
            ("addons", "Add-ons"),
            ("playback", "Playback"),
            ("catalog", "Catalog"),
            ("library", "Library"),
            ("agent-access", "Agent access"),
            ("sound", "Sound analysis"),
            ("listenbrainz", "ListenBrainz"),
            ("cleanup", "Cleanup"),
            ("notifications", "Notifications"),
            ("diagnostics", "Diagnostics"),
        ),
    ),
)


PERSONAL_NAV = (MUSIC_NAV,)


SERVER_PAGES = frozenset(page for page, _ in NAV[1][1])


# The pages every account may open after signing in (the others are administrators').
PERSONAL_PAGES = (
    *(page for page, _ in MUSIC_NAV[1]),
    "appearance",
    "quality",
    "new-releases",
    "songs",
    "artwork",
)


HEADERS = {
    "cache-control": "no-store",
    "content-security-policy": (
        "default-src 'none'; style-src 'self'; font-src 'self'; img-src 'self' data:;"
        " manifest-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    ),
    "x-frame-options": "DENY",
    "x-content-type-options": "nosniff",
    "referrer-policy": "same-origin",
}


# Times are <time> elements (``times``); a page with one has the script that writes them in
# the browser's zone, at the end of its body.
TIME_ELEMENT = "<time datetime="


TIME_SCRIPT = '<script src="{prefix}/static/times.js" defer></script>\n'


# Saved audio: whether streams are kept, and its limits - on the Cleanup page, not with
# Playback's other settings.
DOWNLOAD_LIMITS = ("keep_streamed_audio", "delivered_days", "delivered_gb")


def _page_of(section: str, key: str) -> str:
    """The name of the page a section's setting is on (for the restart banner)."""
    if section == "delivery":
        if key in PLAN_SETTINGS:
            return "Add-ons"
        return "Cleanup" if key in DOWNLOAD_LIMITS else "Playback"
    if section == "search":
        return "Catalog"
    pages = {
        "catalog": "Catalog",
        "fill": "Library",
        "cleanup": "Cleanup",
        "agents": "Agent access",
        "playlists": "Playlists",
        "notifications": "Notifications",
        "listenbrainz": "ListenBrainz",
    }
    return pages.get(section, "Sound analysis")


def preview_audio(request: Request, audio: bytes, content_type: str) -> Response:
    """A browser can probe two bytes before playing the dashboard's audio snippet."""
    total = len(audio)
    headers = {
        **HEADERS,
        "accept-ranges": "bytes",
        "content-type": content_type or "application/octet-stream",
    }
    asked = request.headers.get("range", "")
    if asked.startswith("bytes=") and "," not in asked:
        try:
            part = ByteRange.parse(asked)
            span = part.resolve(total) if part else None
        except ValueError:
            span = None
        if span is None:
            headers["content-range"] = f"bytes */{total}"
            return Response(b"", 416, headers=headers)
        first, last = span
        headers["content-range"] = f"bytes {first}-{last}/{total}"
        return Response(audio[first : last + 1], 206, headers=headers)
    return Response(audio, 200, headers=headers)


# The plan's own delivery settings: saved with the plan on Add-ons, not on Playback.
PLAN_SETTINGS = ("ready_checks", "ready_handover_seconds")


class Host(Protocol):
    """What the dashboard needs of the running Shijhon (``ShijhonApp``)."""

    configured: Settings
    locked: Locked  # the dashboard's settings the environment sets
    services: Services | None
    agents: Agents | None  # agent access, when an agent address is set
    forwarding: Forwarding  # who the client is
    restarting: bool  # a restart was asked for and is under way
    readiness: Readiness | None  # whether apps can use the library (once started)
    proxy: ProxyApp
    apps: ConnectedApps  # the apps seen in requests

    @property
    def can_restart(self) -> bool:
        """Whether a restart can be asked for: something starts Shijhon again here."""

    def restart_problem(self) -> str | None:
        """Why a restart now would not bring Shijhon back where it is (None: nothing)."""

    def begin_restart(self) -> bool:
        """Stop in order and start again (False: not possible here, or under way)."""

    def try_spawn(self, work: Callable[[], Coroutine[Any, Any, None]]) -> bool:
        """Run work in the background for the app's lifetime (False: not started)."""


class Refused(Exception):
    def __init__(self, response: Response) -> None:
        self.response = response


class Unverified(Refused):
    """Navidrome could not confirm the signed-in account: its local ``session`` is known."""

    def __init__(self, response: Response, session: Session) -> None:
        super().__init__(response)
        self.session = session


def printable(text: str) -> str:
    return "".join(ch if ch.isprintable() else "?" for ch in text)[:64]


@dataclass
class Flash:
    page: str
    words: str = ""  # an ok notice
    keys: tuple[str, ...] = ()  # rows saved just now
    status: str = ""  # the form's status line
    addon: int | None = None  # the add-on the flash is about
    part: str = ""  # the form on the page it is about (the Library's main switch, say)
    tone: str = "ok"  # the notice's: ok | info | error


def _saved(written: sections.Written) -> str | Markup:
    gone = [key for key, _ in written.displaced if key not in written.changed]
    count = len(written.changed) + len(written.removed) + len(gone)
    if not count:
        return "Nothing to save: no setting changed"
    return Markup("Saved {} change{} at {}").format(
        count, "s" if count != 1 else "", hm(time.time())
    )


def own_page(path: str, target: str) -> str | None:
    """``target`` (a page to return to, from a form or a query) when it is a page of the
    dashboard at the public path ``path``; None for anything else. Its path, before any
    query or fragment, must be a plain path under ``path`` (``prefix.plain_path``): no
    dot segment, empty part, backslash or escaped separator in any spelling, so the
    browser resolves it to the very path that was checked. Query and fragment are kept
    as they are: they cannot change where the path leads."""
    if len(target) > 2000 or any(ch.isspace() or not ch.isprintable() for ch in target):
        return None
    cut = min(at for at in (target.find("?"), target.find("#"), len(target)) if at >= 0)
    page = target[:cut]
    if not page.isascii() or not page.startswith(path + "/"):
        return None
    return target if plain_path(page.encode()) else None


def _secure(request: Request) -> bool:
    forwarded = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return request.url.scheme == "https" or forwarded == "https"


class DashboardCore:
    def __init__(
        self,
        host: Host,
        *,
        resolver: Resolver = system_resolver,
    ) -> None:
        self.host = host
        # The dashboard's path at the public address: under [server] path_prefix. Every
        # link, redirect, "next" page and cookie path is made from it. The routes are under
        # ``PATH``: requests come with the prefix as their ``root_path`` (``proxy/prefix.py``),
        # so ``request.url.path`` is the public path too.
        self.path = getattr(host, "prefix", "") + PATH
        self.resolver = resolver
        self.env = Environment(
            loader=PackageLoader("shijhon.dashboard", "templates"),
            autoescape=True,
            undefined=StrictUndefined,
            trim_blocks=True,
            lstrip_blocks=True,
        )
        self.env.filters.update(
            hm=hm,
            day=day,
            when=when,
            recorded=recorded,
            number=format_number,
            count=lambda n: f"{n:,}",
            size=status.size_text,
            spoken_unit=spoken_unit,
        )
        self.attempts = Attempts()
        # The client's address, as the proxy names it for Navidrome.
        self.forwarding = host.forwarding
        # (Its manifest requests take their turn at each add-on's request limit.)
        self.checks = ManifestChecks(resolver=resolver, pace=self._pace)
        self.errors = RecentErrors()
        self.started_at = time.time()
        self.store: Store | None = None
        self.saved: SavedSettings | None = None
        self.sessions: Sessions | None = None
        self.running: Settings | None = None  # what the services use now
        self.problems: dict[str, str] = {}
        self.addons_handed_back = False
        # An upgrade that went on without its snapshot, read once at startup (only a start
        # writes it): shown to administrators until one dismisses it.
        self.skipped: Skipped | None = None
        self.catalog_check: status.CatalogCheck | None = None
        self.describer = library.Describer()
        self.jobs = library.Jobs()
        self._albums: tuple[float, set[str] | None] | None = None
        self._progress: tuple[tuple[int, int], float] | None = None  # (done, todo), since
        self._flash: dict[str, Flash] = {}
        # The Add-ons page's last test song of each session (``test_song.Result``, with
        # the first bytes of its audio), and one test at a time.
        self._tests: dict[str, Any] = {}
        self._testing = anyio.Lock()
        self._http: httpx.AsyncClient | None = None
        self._storage: status.Storage | None = None
        self._addon_saves = KeyedLocks()
        # One save of a section at a time: what it writes follows from what is saved (the
        # catalog's kind and whose settings are saved with it).
        self._section_saves = KeyedLocks()
        self._cleanup_saves = anyio.Lock()
        # The cleanup's confirmations shown, by session: (nonce, the settings, when).
        self._confirmations: dict[str, tuple[str, tuple[Any, ...], float]] = {}
        self._verified: dict[str, tuple[float, Principal]] = {}
        self._verification = KeyedLocks()
        self._form_key = os.urandom(32)  # add-on forms' versions (``_addon_version``)
        # This run of Shijhon: another one after a restart (the page that waits for a
        # restart to end asks for it; it says nothing else).
        self.boot = os.urandom(8).hex()
        # Each add-on's settings saved through a visible field (``saved.SHOWN``), as last
        # read: at every page and before every save.
        self._marks: dict[int, dict[str, str]] = {}

    # --- lifecycle ----------------------------------------------------------------------

    def listen(self) -> None:
        logging.getLogger("shijhon").addHandler(self.errors)

    def attach(self, store: Store, running: Settings, problems: dict[str, str]) -> None:
        """Called at the end of Shijhon's startup with what its services were built from."""
        self.store = store
        self.saved = SavedSettings(store)
        self.sessions = Sessions(store)
        self.running = running
        self.problems = dict(problems)
        self._http = connect.async_client(self.host.configured.navidrome.socket, timeout=10.0)

    async def aclose(self) -> None:
        logging.getLogger("shijhon").removeHandler(self.errors)
        if self._http is not None:
            await self._http.aclose()

    @property
    def services(self) -> Services | None:
        return self.host.services

    # --- responses ----------------------------------------------------------------------

    def _see(self, where: str) -> Response:
        return RedirectResponse(f"{self.path}{where}", status_code=303, headers=HEADERS)

    async def _render(
        self,
        template: str,
        *,
        session: Session | None,
        current: str = "",
        status_code: int = 200,
        **context: Any,
    ) -> HTMLResponse:
        accent = (
            await self.saved.accent(session.user_id if session else "")
            if self.saved is not None
            else DEFAULT_ACCENT
        )
        # The Server pages have the script of the sidebar's settings search, which asks for
        # its list; elsewhere its field opens the page of results.
        context["find_script"] = bool(session and session.is_admin) and (
            current in SERVER_PAGES or template == "settings_find.html"
        )
        # Only music pages with the listening controls can play an audio preview.
        song_controls = template in {
            "home.html",
            "history.html",
            "home_songs.html",
            "_home_songs.html",
            "playlists.html",
            "playlist_requests.html",
            "playlist_imports.html",
            "catalog_search.html",
            "collection.html",
            "song.html",
            "editions.html",
            "exclusions.html",
            "taste.html",
            "discovery.html",
            "tune.html",
        }
        html = self.env.get_template(template).render(
            song_controls=song_controls,
            prefix=self.path,
            root=self.path.removesuffix(PATH),  # Shijhon's own path (Navidrome's pages)
            accent=accent,
            user=session.username if session else "",
            csrf=session.csrf if session else "",
            current=current,
            nav=NAV if session and session.is_admin else PERSONAL_NAV,
            is_admin=bool(session and session.is_admin),
            home="home",
            song_session=session,
            **legal_context(),
            pending=await self._pending() if session and session.is_admin else [],
            # "Restart Shijhon" is offered where something starts Shijhon again.
            can_restart=bool(session and session.is_admin) and self.host.can_restart,
            upgraded=self.skipped if session and session.is_admin else None,
            attention=await self._attention() if session and session.is_admin else {},
            **context,
        )
        headers = dict(HEADERS)
        if template == "home.html":
            headers["content-security-policy"] += "; worker-src 'self'"
        # A page that shows a time has the script that writes it in the browser's zone.
        timed = TIME_ELEMENT in html
        if timed:
            html = html.replace("</body>", TIME_SCRIPT.format(prefix=self.path) + "</body>", 1)
        if (
            song_controls
            or template
            in {
                "addons.html",
                "library.html",
                "_library_lists.html",
                "music_imports.html",
                "music_import_manage.html",
                # Their running work updates by itself (``progress.js``).
                "downloads.html",
                "new_releases.html",
            }
            or context.get("find_script")
        ):
            headers["content-security-policy"] += "; script-src 'self'; connect-src 'self'"
            if song_controls:
                headers["content-security-policy"] += "; media-src 'self' blob:"
            elif template == "addons.html":
                headers["content-security-policy"] += "; media-src 'self'"
        elif timed:
            headers["content-security-policy"] += "; script-src 'self'"
        return HTMLResponse(html, status_code, headers=headers)

    async def _attention(self) -> dict[str, tuple[int, str]]:
        """The sidebar's counts, by page, with their words: albums that need a look on the
        Library page and add-ons whose operator must sign in (as the Add-ons page shows them). Read
        from Shijhon's own database and memory, nothing asked elsewhere; a count that can't
        be read is left out, and none is shown for nothing."""
        services, store = self.services, self.store
        found: dict[str, tuple[int, str]] = {}
        if services is None or store is None:
            return found

        async def review() -> int:
            fills = services.fills
            return 0 if fills is None else await library.look_count(store, fills.scope)

        async def signing_in() -> int:
            return sum(self._signing_in(addon) for addon in await services.sources.stored())

        async def number(page: str, count: Callable[[], Awaitable[int]]) -> int:
            try:
                return await count()
            except Exception:  # (the page shows without it)
                log.debug("the sidebar's count for %s could not be read", page, exc_info=True)
                return 0

        if albums := await number("library", review):
            needs = "albums need" if albums != 1 else "album needs"
            found["library"] = (albums, f"{albums:,} {needs} a look")
        if addons := await number("addons", signing_in):
            needs = "add-ons need" if addons != 1 else "add-on needs"
            found["addons"] = (addons, f"{addons:,} {needs} sign-in")
        return found

    async def _form(self, request: Request) -> dict[str, str]:
        """A submitted form (URL-encoded; an empty body is an empty form). A field sent twice
        keeps its last value (a checkbox after its hidden "false")."""
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_FORM_BYTES:
                raise Refused(PlainTextResponse("The form is too large.\n", 413, headers=HEADERS))
        kind = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if body and kind != "application/x-www-form-urlencoded":
            raise Refused(PlainTextResponse("Send the form from the page.\n", 415, headers=HEADERS))
        try:
            pairs = parse_qsl(body.decode(), keep_blank_values=True, max_num_fields=500)
        except (UnicodeDecodeError, ValueError):
            raise Refused(PlainTextResponse("Unreadable form.\n", 400, headers=HEADERS)) from None
        return dict(pairs)

    # --- sign-in ------------------------------------------------------------------------

    async def _session(self, request: Request, *, cached: bool = False) -> Session:
        """Verify the owner; only collection sub-resources reuse a proof for three seconds."""
        session = await self._local_session(request)
        async with self._verification.hold(session.token_hash):
            known = self._verified.get(session.token_hash) if cached else None
            if known and known[0] > time.monotonic():
                return replace(session, username=known[1].username, principal=known[1])
            self._verified.pop(session.token_hash, None)
            return await self._verify_session(session, cached=cached)

    async def _local_session(self, request: Request) -> Session:
        """The request's signed-in, unexpired session as this installation knows it, before
        any check with Navidrome."""
        if self.sessions is None:
            raise Refused(PlainTextResponse("Shijhon is starting.\n", 503, headers=HEADERS))
        session = await self.sessions.get(request.cookies.get(SESSION_COOKIE))
        if session is None:
            where = request.url.path if request.method == "GET" else f"{self.path}/collection"
            raise Refused(self._see(f"/sign-in?next={quote(where, safe='/')}"))
        return session

    def still_signed_in(
        self, session: Session
    ) -> Callable[[aiosqlite.Connection], Awaitable[None]]:
        """A check, within a transaction, that ``session`` is still signed in, for the steps
        that take up the account's saved sign-in for this request (Playlists, Downloads): a
        request admitted before a sign-in ended its session (a password change) takes up
        nothing of that newer sign-in, and is sent to sign in."""

        async def check(db: aiosqlite.Connection) -> None:
            if not await Sessions.alive(db, session.token_hash):
                raise Refused(self._see("/sign-in"))

        return check

    async def _verify_session(self, session: Session, *, cached: bool) -> Session:
        assert self.sessions is not None
        services = self.services
        try:
            if not services or not services.navidrome:
                raise AccessUnavailable
            principal = await AccessService(services.navidrome).personal(
                session.username, expected_user_id=session.user_id
            )
        except AccessDenied:
            self._verified.clear()
            await self.sessions.end_owner(session.user_id)
            log.info("dashboard: a session ended because identity or library access changed")
            raise Refused(self._see("/sign-in?reason=access")) from None
        except AccessUnavailable:
            self._verified.pop(session.token_hash, None)
            raise Unverified(
                await self._render(
                    "unverified.html",
                    session=None,
                    status_code=503,
                    title="Account access can't be checked",
                ),
                session,
            ) from None
        if cached:
            if len(self._verified) >= 1000:
                self._verified.pop(next(iter(self._verified)))
            self._verified[session.token_hash] = (time.monotonic() + 3, principal)
        return replace(session, username=principal.username, principal=principal)

    def _page(
        self,
        handler: Callable[[Request, Session], Awaitable[Response]],
        *,
        form_reader: Callable[[Request], Awaitable[dict[str, str]]] | None = None,
    ) -> Callable[[Request], Awaitable[Response]]:
        """Installation pages require a currently verified administrator."""
        return self._personal_page(handler, form_reader=form_reader, require_admin=True)

    def _personal_page(
        self,
        handler: Callable[[Request, Session], Awaitable[Response]],
        *,
        form_reader: Callable[[Request], Awaitable[dict[str, str]]] | None = None,
        require_admin: bool = False,
        cache_identity: bool = False,
        verify: bool = True,
        unverified: Callable[[Request, Session], Awaitable[Response]] | None = None,
    ) -> Callable[[Request], Awaitable[Response]]:
        """Own-account pages; identity/library verification precedes form reads/work.

        Collection adapters can wrap their routes with this callback. Session.user_id
        is immutable; session.principal contains this request's current native grants.
        ``verify`` False: the signed-in session and its form token are the authority, with
        no check with Navidrome (and no current grants), for a form that can only take the
        account's own access away, so that it works while Navidrome is down.
        ``unverified``: the page a GET gets, with the signed-in session as this
        installation knows it, when Navidrome can't confirm the account (it shows only
        what the session alone may do).
        """
        if not verify and require_admin:
            raise ValueError("an administrator's page is always verified")

        async def endpoint(request: Request) -> Response:
            try:
                session = (
                    await self._local_session(request)
                    if not verify
                    else await self._session(request, cached=True)
                    if cache_identity and request.method in ("GET", "HEAD")
                    else await self._session(request)
                )
                if not verify and not session.user_id:  # (verification fails closed too)
                    raise Refused(self._see("/sign-in?reason=access"))
                if require_admin and not session.is_admin:
                    raise Refused(
                        PlainTextResponse(
                            "This page requires a Navidrome administrator.\n", 403, headers=HEADERS
                        )
                    )
                if request.method == "POST":
                    request.state.form = await self._checked_form(request, session, form_reader)
                elif request.method == "HEAD":
                    # Starlette adds HEAD to GET routes. Keep every page handler on its
                    # read path, including a newly added handler that tests for GET.
                    request = Request({**request.scope, "method": "GET"}, request.receive)
                return await handler(request, session)
            except Unverified as failed:
                if unverified is not None and request.method in ("GET", "HEAD"):
                    return await unverified(
                        Request({**request.scope, "method": "GET"}, request.receive),
                        failed.session,
                    )
                return failed.response
            except Refused as refused:
                return refused.response

        return endpoint

    async def _checked_form(
        self,
        request: Request,
        session: Session,
        reader: Callable[[Request], Awaitable[dict[str, str]]] | None = None,
    ) -> dict[str, str]:
        if request.headers.get("sec-fetch-site", "same-origin") == "cross-site":
            raise Refused(PlainTextResponse("Cross-site form refused.\n", 403, headers=HEADERS))
        form = await (reader or self._form)(request)
        if not same(form.get("csrf", ""), session.csrf):
            log.warning("dashboard: a form without its session's token was refused")
            raise Refused(
                PlainTextResponse(
                    "The form has expired. Go back, reload the page and try again.\n",
                    403,
                    headers=HEADERS,
                )
            )
        return form

    def _personal_api(
        self,
        handler: Callable[[Request, Session], Awaitable[Response]],
        *,
        require_admin: bool = False,
    ) -> Callable[[Request], Awaitable[Response]]:
        """Authorize private JSON/binary requests before their bodies are consumed.

        The handler owns bounded JSON parsing or binary streaming. CSRF travels in a
        header so an upload never needs parsing or staging before authorization.
        """

        def refused(code: str, message: str, status: int) -> JSONResponse:
            return JSONResponse({"error": code, "message": message}, status, headers=HEADERS)

        async def endpoint(request: Request) -> Response:
            try:
                session = await self._session(request)
                if require_admin and not session.is_admin:
                    return refused("admin_required", "This action requires an administrator.", 403)
                if request.headers.get("sec-fetch-site") == "cross-site":
                    return refused("origin_refused", "Send this request from Shijhon.", 403)
                origins = request.headers.getlist("origin")
                if origins:
                    try:
                        supplied = urlsplit(origins[0])
                        expected = urlsplit(
                            ("https" if _secure(request) else request.url.scheme)
                            + "://"
                            + request.url.netloc
                        )

                        def authority(url: SplitResult) -> tuple[str, str | None, int | None]:
                            return (
                                url.scheme,
                                url.hostname,
                                url.port or (443 if url.scheme == "https" else 80),
                            )

                        valid = (
                            len(origins) == 1
                            and supplied.scheme in ("http", "https")
                            and supplied.username is None
                            and supplied.password is None
                            and not supplied.path
                            and not supplied.query
                            and not supplied.fragment
                            and authority(supplied) == authority(expected)
                        )
                    except ValueError:
                        valid = False
                    if not valid:
                        return refused("origin_refused", "Send this request from Shijhon.", 403)
                if request.method not in ("GET", "HEAD"):
                    tokens = request.headers.getlist("x-csrf-token")
                    if len(tokens) != 1 or not same(tokens[0], session.csrf):
                        return refused("csrf_refused", "Reload the import page and try again.", 403)
                return await handler(request, session)
            except Refused as failure:
                status = failure.response.status_code
                if status >= 500:
                    return refused(
                        "access_unavailable",
                        "Account access could not be verified. Try again.",
                        503,
                    )
                if status in (301, 302, 303, 307, 308):
                    if "reason=access" in failure.response.headers.get("location", ""):
                        return refused(
                            "access_changed", "Your account or music-library access changed.", 403
                        )
                    return refused("sign_in_required", "Sign in to continue this import.", 401)
                return refused("request_refused", "This request was refused.", status)

        return endpoint

    # --- shared -------------------------------------------------------------------------

    def _flash_for(self, session: Session, page: str) -> Flash | None:
        flash = self._flash.get(session.token_hash)
        if flash is not None and flash.page == page:
            del self._flash[session.token_hash]
            return flash
        return None

    def _remember(self, session: Session, flash: Flash) -> None:
        self._flash[session.token_hash] = flash
        if len(self._flash) > 1000:
            self._flash.pop(next(iter(self._flash)))

    async def _pending(self) -> list[dict[str, Any]]:
        """Saved settings that wait for a restart, with when they were saved: those that
        apply after a restart, and any live one that could not be applied."""
        if self.saved is None or self.running is None:
            return []
        saved = await self.saved.all()
        applying, _ = effective(self.host.configured, saved, locked=self.host.locked)
        waiting = []
        # The Catalog page shows the catalog and its add-on as one choice unless the
        # environment sets either (``_one_catalog_choice``): one waiting setting then.
        env = self.host.locked.get("catalog", {})
        one_choice = "kind" not in env and "addon" not in env
        for section in SECTIONS:
            if section in self.problems:
                continue  # its saved values were refused at startup (its page says why)
            now, running = getattr(applying, section), getattr(self.running, section)
            fields = sections.fields_of(section, sections.kind_of(section, now))
            for f in fields:
                # (A setting the running catalog's adapter does not have: at its default.)
                if getattr(now, f.key, f.builtin) == getattr(running, f.key, f.builtin):
                    continue
                label = f.meta.label
                if section == "catalog" and f.key == "addon" and one_choice:
                    kind = next((k for k in fields if k.key == "kind"), None)
                    if kind is not None:
                        if now.kind != running.kind:
                            continue  # (listed once, as the catalog)
                        label = kind.meta.label  # another add-on's catalog: the catalog
                item = saved.get(section, {}).get(f.key)
                waiting.append(
                    {
                        "label": label,
                        "page": _page_of(section, f.key),
                        "at": item.saved_at if item else None,
                    }
                )
        if self.addons_handed_back:
            waiting.append(
                {"label": "Add-on list from the configuration file", "page": "Add-ons", "at": None}
            )
        return waiting

    async def _addon_names(self, section: str = "") -> list[str]:
        """The add-ons a setting that names one may choose: the catalog's, those that
        supply a catalog (``_has_catalog``)."""
        addons = await self._stored()
        if section == "catalog":
            await self.checks.check(addons)
            return [addon.name for addon in addons if self._has_catalog(addon)]
        return [addon.name for addon in addons]

    def _has_catalog(self, addon: StoredSource) -> bool:
        """Whether the add-on can be the catalog: its manifest, as last read, declares one
        (``Manifest.catalog``)."""
        check = self.checks.known(addon)
        return bool(check is not None and check.manifest and check.manifest.catalog)

    async def _catalog_only_names(self) -> list[str]:
        addons = await self._stored()
        audio = self._audio_ids(addons)
        return [addon.name for addon in addons if addon.id not in audio]

    async def _running_section(
        self, section: str, keys: list[str], values: Any, interim: list[str] | None = None
    ) -> list[str]:
        """Apply the live ones of ``keys`` to the services; returns those applied (keys given
        a value meanwhile are added to ``interim``)."""
        services = self.services
        if services is None or self.running is None or not keys:
            return []
        try:
            applied = await live.apply(services, section, keys, values, interim)
        except Exception:
            log.exception(
                "dashboard: applying %s settings failed; they apply after a restart", section
            )
            return []
        part = getattr(self.running, section).model_copy(
            update={key: getattr(values, key) for key in applied}
        )
        self.running = self.running.model_copy(update={section: part})
        return applied

    async def _save(
        self,
        session: Session,
        section: str,
        form: dict[str, str],
        interim: list[str] | None = None,
        *,
        whole: bool = True,
        held: bool = False,
    ) -> tuple[sections.Submitted, sections.Written | None, list[str]]:
        """Check and save a form's settings of one section, and apply the live ones: (the
        submission, what was written or None when it has problems, the keys applied).
        ``held``: the caller holds the section's saves (``_section_saves``)."""
        assert self.saved is not None
        async with contextlib.nullcontext() if held else self._section_saves.hold(section):
            saved = await self.saved.all()
            names = await self._addon_names(section)
            submitted = await sections.submit(
                section,
                self.host.configured,
                saved,
                form,
                addon_names=names,
                locked=self.host.locked,
            )
            if submitted.problems:
                return submitted, None, []
            written = sections.writes(
                section, self.host.configured, saved, submitted, locked=self.host.locked
            )
            if written.writes:
                await self.saved.put(section, written.writes, session.username)
            if whole:  # a form with all of the section's settings replaces what did not fit
                self.problems.pop(section, None)
            # (Applied before another save of the section - an add-on's rename - may write:
            # what runs is what was saved last.)
            applied = await self._running_section(
                section, written.changed, submitted.candidate, interim
            )
        if written.changed:
            kind = sections.kind_of(section, submitted.candidate)
            secret = {f.key for f in sections.fields_of(section, kind) if f.kind == "secret"}
            log.info(
                "dashboard: %s saved %s",
                printable(session.username),
                ", ".join(
                    f"{section}.{key}"
                    + (" (secret)" if key in secret else "")
                    + ("" if key in applied else " (applies after a restart)")
                    for key in written.changed
                ),
            )
        if written.displaced:
            log.info(
                "dashboard: %s moved an address to another host: the saved %s was removed",
                printable(session.username),
                ", ".join(f"{section}.{key}" for key, _ in written.displaced),
            )
        if written.removed:
            log.info(
                "dashboard: %s removed the saved %s (the environment sets it)",
                printable(session.username),
                ", ".join(f"{section}.{key}" for key in written.removed),
            )
        return submitted, written, applied

    async def _restart(self, session: Session, target: str) -> Response:
        """``restart_now``'s restart, after which the waiting page goes on to ``target``."""
        if not self.host.restarting:
            if not self.host.can_restart:
                why = (
                    "Nothing here starts Shijhon again after it stops. Restart it where it is run."
                )
            elif (problem := self.host.restart_problem()) is not None:
                log.warning("dashboard: not restarted: %s", problem)
                why = f"Nothing was stopped: {problem}. Correct it, then restart Shijhon."
            elif self.host.begin_restart():
                log.info("dashboard: %s restarts Shijhon", printable(session.username))
                why = ""
            else:
                why = "Shijhon is stopping. It was not restarted."
            if why:
                return await self._render(
                    "restarting.html",
                    session=session,
                    title="Not restarted",
                    status_code=409,
                    refused=why,
                    next=target,
                )
        return self._see(f"/restarting?boot={self.boot}&next={quote(target, safe='/')}")

    async def _addon_identity(self, name: str) -> str | None:
        if self.services is None or not name:
            return None
        try:
            with pacing.urgent(pacing.CHECK), anyio.fail_after(2):
                for source in await self.services.sources.enabled():
                    if source.name == name:
                        manifest = await source.addon.manifest()
                        declared = manifest.full_catalog
                        return declared.identity if declared else ""
        except (AddonError, TimeoutError):
            pass
        return None

    def _signing_in(self, addon: StoredSource) -> bool:
        """Whether the add-on shows "Needs sign-in" (``_health``): on, and it or its manifest
        said its operator must sign in."""
        if not addon.enabled:
            return False
        if self.services is not None and self.services.sources.attention(addon.id) is not None:
            return True
        check = self.checks.known(addon)
        return check is not None and check.error == NEEDS_SIGN_IN

    async def _pace(self, url: str, base_url: str) -> AddonPace | None:
        """The limits of the add-on origin ``url`` is at: the dashboard's manifest
        requests count there like any request, after everything a listener waits for."""
        return None if self.services is None else await self.services.sources.pace_at(url, base_url)

    async def _stored(self) -> list[StoredSource]:
        services = self.services
        if services is None:
            raise Refused(PlainTextResponse("Shijhon is starting.\n", 503, headers=HEADERS))
        return await services.sources.stored()

    def _catalog_only(self, addon: StoredSource) -> bool:
        """Whether the add-on is a catalog only: its manifest, as last read, declares no
        ``stream`` (``Manifest.streams``, as the routing's ``Source.streams``) - Shijhon
        never asks it for audio. One whose manifest could not be read is not (it stays among
        the others, with its problem)."""
        check = self.checks.known(addon)
        return bool(check is not None and check.manifest and not check.manifest.streams)

    def _audio(self, addons: list[StoredSource]) -> list[StoredSource]:
        """The add-ons in the order audio is asked for: all but those that are a catalog
        only, by their steps, then in the list's order - as plays ask them
        (``SourceRegistry.streaming``): one outside the plan whose manifest is not known
        comes after the plan's steps, never between the add-ons of one."""
        audio = [addon for addon in addons if not self._catalog_only(addon)]
        return sorted(audio, key=lambda addon: (addon.step, addon.position, addon.id))

    def _audio_ids(self, addons: list[StoredSource]) -> list[int]:
        """The IDs of ``_audio``."""
        return [addon.id for addon in self._audio(addons)]

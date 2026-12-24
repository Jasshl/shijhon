"""Prepare the connected owner's native playlists, without history or curation."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from shijhon.dashboard.auth import Session
from shijhon.downloads import Preparation
from shijhon.downloads.model import ConnectionRequired, PreparationError, SignInRequired
from shijhon.downloads.repository import BATCH_PAGE, SHOWN_ITEMS
from shijhon.playlists.model import PlaylistError

if TYPE_CHECKING:
    from shijhon.dashboard.app import Dashboard

# A disconnect refused while songs are being prepared (``Pages.disconnect``).
DISCONNECT_REFUSED = (
    "Downloads stay connected while songs are being prepared. Cancel preparation, wait for"
    " the current songs to finish, then disconnect."
)


def _offset(request: Request, key: str = "offset") -> int:
    value = request.query_params.get(key, "")
    return int(value) if value.isdecimal() and len(value) <= 8 else 0


class Pages:
    def __init__(self, dashboard: Dashboard) -> None:
        self.dashboard = dashboard

    @property
    def service(self) -> Preparation:
        service = getattr(self.dashboard.services, "downloads", None)
        if service is None:
            raise PreparationError("Download services are starting.")
        return cast(Preparation, service)

    def routes(self) -> list[Route]:
        page = self.dashboard._personal_page
        return [
            Route("/downloads", page(self.index, unverified=self.outage), methods=["GET"]),
            Route("/downloads/{batch}/failed", page(self.failed), methods=["GET"]),
            Route("/downloads/connection", page(self.connect), methods=["POST"]),
            # A disconnect only takes access away: the session is enough (``disconnect``).
            Route("/downloads/disconnect", page(self.disconnect, verify=False), methods=["POST"]),
            Route("/downloads/prepare", page(self.prepare), methods=["POST"]),
            Route("/downloads/{batch}/action", page(self.action), methods=["POST"]),
        ]

    async def render(
        self,
        session: Session,
        error: str = "",
        *,
        sign_in_again: bool = False,
        live: bool = False,
        offset: int = 0,
    ) -> Response:
        """The page, read only: a page load, also after a refused form, saves nothing and
        changes no preparation. A saved sign-in Downloads may take up is used to show the
        playlists, and saved at the next **Prepare**, **Resume** or **Retry**. Each of them
        takes up the saved sign-in only while the session is still signed in
        (``Dashboard.still_signed_in``). ``live``: only the progress is read again
        (``progress.js``), so the playlists are not asked of Navidrome; whether Downloads
        hold a copy of the sign-in says whether the account is connected."""
        connected, disconnected, copy, busy = False, False, False, False
        playlists: list[dict[str, object]] = []
        batches: list[dict[str, Any]] = []
        try:
            service = self.service
            batches = await service.repo.batches(session.user_id, offset=offset)
            copy = await service.has_copy(session.user_id)
            busy = service.busy(session.user_id)
            if live:
                connected = copy
            else:
                playlists = await service.playlists_for(
                    session.user_id,
                    session.username,
                    guard=self.dashboard.still_signed_in(session),
                )
                connected = True
        except ConnectionRequired:
            disconnected = True
        except (PreparationError, PlaylistError) as exc:
            if not error:
                error = (
                    str(exc)
                    if isinstance(exc, PreparationError)
                    else "Navidrome could not check your saved sign-in. Try again in a moment."
                )
                sign_in_again = isinstance(exc, SignInRequired)
        return await self.dashboard._render(
            "downloads.html",
            session=session,
            current="downloads",
            error=error,
            sign_in_again=sign_in_again,
            connected=connected,
            disconnected=disconnected,
            copy=copy,
            busy=busy,
            playlists=playlists,
            batches=batches,
            offset=offset,
            previous=max(0, offset - BATCH_PAGE) if offset else None,
            following=offset + BATCH_PAGE
            if batches and offset + BATCH_PAGE < batches[0]["batch_count"]
            else None,
        )

    async def index(self, request: Request, session: Session) -> Response:
        refused = request.query_params.get("disconnect") == "refused"
        return await self.render(
            session,
            DISCONNECT_REFUSED if refused else "",
            live=request.query_params.get("part") == "progress",
            offset=_offset(request),
        )

    async def failed(self, request: Request, session: Session) -> Response:
        ident = request.path_params["batch"]
        offset = _offset(request)
        try:
            batch = await self.service.repo.store.fetchone(
                "SELECT title,state FROM audio_batches WHERE id=? AND owner=?",
                [ident, session.user_id],
            )
            if batch is None:
                raise PreparationError("That preparation batch is unavailable.")
            rows = await self.service.repo.failures(session.user_id, ident, offset)
        except PreparationError as exc:
            return await self.render(session, str(exc))
        return await self.dashboard._render(
            "download_failures.html",
            session=session,
            current="downloads",
            ident=ident,
            start=_offset(request, "start"),
            playlist=batch["title"],
            failures=rows[:SHOWN_ITEMS],
            previous=max(0, offset - SHOWN_ITEMS) if offset else None,
            following=offset + SHOWN_ITEMS if len(rows) > SHOWN_ITEMS else None,
            retry=bool(rows)
            and batch["state"] in ("paused", "canceled", "finished", "complete")
            and await self.service.has_copy(session.user_id),
        )

    async def outage(self, request: Request, session: Session) -> Response:
        """The page while Navidrome can't confirm the account (``unverified``): it says so
        and, when Downloads hold a copy of the sign-in, offers to disconnect them with the
        signed-in session alone (``disconnect``). Nothing else of the account is shown: no
        playlists and no preparation."""
        copy = False
        busy = False
        try:
            service = self.service
            copy = await service.has_copy(session.user_id)
            busy = service.busy(session.user_id)
        except PreparationError:  # (starting)
            pass
        return await self.dashboard._render(
            "unverified.html",
            session=None,
            status_code=503,
            title="Account access can't be checked",
            disconnect_csrf=session.csrf if copy else "",
            disconnect_note=(
                DISCONNECT_REFUSED
                if busy or request.query_params.get("disconnect") == "refused"
                else ""
            ),
        )

    async def connect(self, request: Request, session: Session) -> Response:
        """Connect downloads again with the saved sign-in: no password is asked."""
        try:
            await self.service.connect(
                session.user_id, session.username, guard=self.dashboard.still_signed_in(session)
            )
            return self.dashboard._see("/downloads")
        except PreparationError as exc:
            return await self.render(
                session, str(exc), sign_in_again=isinstance(exc, SignInRequired)
            )

    async def disconnect(self, request: Request, session: Session) -> Response:
        """Delete the Downloads copy. The signed-in session and its form token are the
        authority (the route is not verified with Navidrome, and this asks Navidrome
        nothing), so Downloads can be disconnected while Navidrome is down or refuses the
        copy. So every answer is a redirect to the (verified) page: nothing personal is
        shown here."""
        try:
            service = self.service
        except PreparationError:  # (starting: the page says so)
            return self.dashboard._see("/downloads")
        try:
            await service.disconnect(session.user_id)
        except PreparationError:  # (songs are being prepared)
            return self.dashboard._see("/downloads?disconnect=refused")
        return self.dashboard._see("/downloads")

    async def prepare(self, request: Request, session: Session) -> Response:
        try:
            await self.service.prepare(
                session.user_id,
                session.username,
                request.state.form.get("playlist", ""),
                guard=self.dashboard.still_signed_in(session),
            )
            return self.dashboard._see("/downloads")
        except (PreparationError, PlaylistError) as exc:
            return await self.render(
                session,
                str(exc)
                if isinstance(exc, PreparationError)
                else "The playlist could not be read.",
                sign_in_again=isinstance(exc, SignInRequired),
            )

    async def action(self, request: Request, session: Session) -> Response:
        try:
            await self.service.action(
                session.user_id,
                session.username,
                request.path_params["batch"],
                request.state.form.get("action", ""),
                guard=self.dashboard.still_signed_in(session),
            )
            return self.dashboard._see("/downloads")
        except (PreparationError, PlaylistError) as exc:
            return await self.render(
                session,
                str(exc)
                if isinstance(exc, PreparationError)
                else "Navidrome could not check your saved sign-in. Try again in a moment.",
                sign_in_again=isinstance(exc, SignInRequired),
            )

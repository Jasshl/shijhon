"""Signing in to the dashboard and out again."""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING, Any

import aiosqlite
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse, Response

from shijhon.access import AccessDenied, AccessService, AccessUnavailable
from shijhon.dashboard.auth import (
    SUPERSEDED,
    Superseded,
    client_key,
    navidrome_login,
    restore_proof,
    same,
    signed_in_with,
)
from shijhon.dashboard.core import (
    HEADERS,
    PERSONAL_PAGES,
    SESSION_COOKIE,
    SIGNIN_COOKIE,
    DashboardCore,
    Refused,
    _secure,
    own_page,
    printable,
)
from shijhon.playlists.model import Connection

if TYPE_CHECKING:
    import aiosqlite


log = logging.getLogger(__name__)


class SignInPages(DashboardCore):
    async def home(self, request: Request) -> Response:
        try:
            session = await self._session(request)
            return self._see("/addons" if session.is_admin else "/collection")
        except Refused as refused:
            return refused.response

    async def sign_in_page(self, request: Request, **context: Any) -> Response:
        if (
            not context.get("error")
            and request.query_params.get("reauth") != "1"
            and self.sessions is not None
            and await self.sessions.get(request.cookies.get(SESSION_COOKIE))
        ):
            try:
                session = await self._session(request)
                return self._see("/addons" if session.is_admin else "/collection")
            except Refused:
                pass
        token = request.cookies.get(SIGNIN_COOKIE) or os.urandom(24).hex()
        reason = request.query_params.get("reason")
        context.setdefault("error", None)
        context.setdefault("error_title", None)
        if reason == "access" and context["error"] is None:
            context["error"] = "Signed out: your account or library access changed in Navidrome."
        context.setdefault(
            "info",
            "Sign in again to continue. Your settings and library choices are kept."
            if request.query_params.get("reauth") == "1"
            else None,
        )
        response = await self._render(
            "sign_in.html",
            session=None,
            signin_token=token,
            next=context.pop("next", request.query_params.get("next", "")),
            username=context.pop("username", ""),
            status_code=context.pop("status_code", 200),
            **context,
        )
        response.set_cookie(
            SIGNIN_COOKIE,
            token,
            path=self.path,
            httponly=True,
            samesite="strict",
            secure=_secure(request),
        )
        return response

    async def sign_in(self, request: Request) -> Response:
        try:
            form = await self._form(request)
        except Refused as refused:
            return refused.response
        username = form.get("username", "").strip()
        password = form.get("password", "")

        async def again(error: str, title: str | None = None, code: int = 400) -> Response:
            return await self.sign_in_page(
                request,
                error=error,
                error_title=title,
                username=username,
                status_code=code,
                next=form.get("next", ""),
            )

        if not same(form.get("signin", ""), request.cookies.get(SIGNIN_COOKIE, "")):
            return await again(
                "The sign-in form has expired, or this browser keeps no cookies for this site."
                " Try again; cookies must be allowed."
            )
        if self.sessions is None or self._http is None:
            return await again("Shijhon is starting. Try again in a moment.", code=503)
        if not username or not password:
            return await again("Enter a username and a password.")
        peer = request.client.host if request.client else ""
        address = self.forwarding.client(peer, request.headers.raw)
        if not self.attempts.allow(client_key(address, peer)):
            return await again("Too many sign-in attempts. Wait a minute and try again.", code=429)
        login = await navidrome_login(
            self._http, self.host.configured.navidrome.url, username, password, address
        )
        if login.outcome == "unreachable":
            return await again(
                "Sign-in is checked with Navidrome, so it has to be running and reachable. Try"
                " again once it answers.",
                "Navidrome is not answering",
                503,
            )
        if login.outcome == "limited":
            return await again(
                "Navidrome refused more sign-in attempts for now. Wait a minute.", code=429
            )
        if login.outcome == "wrong":
            # Without the username: people type passwords there too.
            log.info("dashboard: a sign-in failed (wrong username or password)")
            return await again(
                "Wrong username or password. Check them in Navidrome if you are unsure."
            )
        services = self.services
        try:
            if not services or not services.navidrome:
                raise AccessUnavailable
            access = AccessService(services.navidrome)
            principal = await access.personal(login.username, expected_user_id=login.user_id)
            # A token epoch lower than the account's recorded one counts only when Navidrome
            # still accepts this sign-in's token (it was restored from a backup).
            restored = await restore_proof(
                self.sessions.store,
                access,
                login.user_id,
                login.epoch,
                login.native_token.get_secret_value(),
            )
        except AccessDenied:
            return await again("This account cannot access Shijhon's library.", code=403)
        except AccessUnavailable:
            return await again("Account access could not be verified. Try again later.", code=503)
        except Superseded:
            log.info("dashboard: a sign-in from before a password change was refused")
            return await again(SUPERSEDED, code=409)
        sessions, ended, token = self.sessions, False, ""

        async def commit(db: aiosqlite.Connection) -> None:
            """In the transaction that saves the sign-in: its token epoch decides, and its
            session is made. A password change since the account's previous sign-in
            (Navidrome's epoch rose) ends the account's other dashboard sessions; a sign-in
            that a password change overtook (a lower epoch, ``Superseded``) saves nothing
            and makes no session, also when another sign-in got in between."""
            nonlocal ended, token
            ended = await signed_in_with(db, login.user_id, login.epoch, restored=restored)
            token, _ = await sessions.create(login.username, login.user_id, db=db)

        try:
            if (
                services.playlists
                and login.token.get_secret_value()
                and login.salt.get_secret_value()
            ):
                # The sign-in saves the salted token Playlists, Downloads and the account's
                # own library reads use, renewed at every sign-in, so no page asks for the
                # password again. Keep prior settings.
                async with services.playlists.changes:
                    old = await services.playlists.repo.connection(login.user_id)
                    values: dict[str, Any] = dict(
                        user_id=login.user_id,
                        username=principal.username,
                        token=login.token,
                        salt=login.salt,
                        epoch=login.epoch,
                    )
                    connected = (
                        old.model_copy(update=values)
                        if old
                        else Connection(**values, history_source="navidrome", use_shared_ai=True)
                    )
                    await services.playlists.repo.connect(connected, also=commit)
            else:
                async with sessions.store.transaction() as db:
                    await commit(db)
        except Superseded:
            log.info("dashboard: a sign-in from before a password change was refused")
            return await again(SUPERSEDED, code=409)
        if ended:
            log.info("dashboard: a password change ended the account's other sessions")
        previous = request.cookies.get(SESSION_COOKIE)
        if previous:
            await self.sessions.end(previous)
        if services.collection_refresh and login.native_token.get_secret_value():
            await services.collection_refresh.signed_in(
                principal, login.native_token.get_secret_value()
            )
        log.info("dashboard: %s signed in", printable(login.username))
        # Only a page of this dashboard (``own_page``); for an account that is no
        # administrator, only one of its own pages.
        target = own_page(self.path, form.get("next", "")) or (
            f"{self.path}/{'addons' if principal.is_admin else 'collection'}"
        )
        page = target.split("?", 1)[0].split("#", 1)[0]
        if not principal.is_admin and not any(
            page == f"{self.path}/{p}" or page.startswith(f"{self.path}/{p}/")
            for p in PERSONAL_PAGES
        ):
            target = f"{self.path}/collection"
        response = RedirectResponse(target, status_code=303, headers=HEADERS)
        response.set_cookie(
            SESSION_COOKIE,
            token,
            max_age=int(self.sessions.lifetime),
            path=self.path,
            httponly=True,
            samesite="lax",
            secure=_secure(request),
        )
        response.delete_cookie(SIGNIN_COOKIE, path=self.path)
        return response

    async def sign_out(self, request: Request) -> Response:
        try:
            if self.sessions is None:
                raise Refused(PlainTextResponse("Shijhon is starting.\n", 503, headers=HEADERS))
            token = request.cookies.get(SESSION_COOKIE)
            session = await self.sessions.get(token)
            if session is not None:
                await self._checked_form(request, session)
                assert token is not None
                await self.sessions.end(token)
                self._verified.pop(session.token_hash, None)
                log.info("dashboard: %s signed out", printable(session.username))
        except Refused as refused:
            return refused.response
        response = self._see("/sign-in")
        response.delete_cookie(SESSION_COOKIE, path=self.path)
        return response

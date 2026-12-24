"""Fresh owner authorization and owner-authenticated native playlist calls."""

from __future__ import annotations

import hashlib
import itertools
import time
import weakref
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urlencode

import anyio
import httpx
from pydantic import SecretStr

from shijhon.access import AccessDenied, AccessService, AccessUnavailable, Principal
from shijhon.navidrome import connect
from shijhon.navidrome.client import NavidromeError, NavidromeService
from shijhon.playlists.model import (
    ErrorAnswer,
    PlaylistError,
    SignInRefused,
    UpstreamUnavailable,
)


class OwnerAuthorization(Protocol):
    """Native credentials without a dependency on listening history or curation."""

    @property
    def user_id(self) -> str: ...

    @property
    def username(self) -> str: ...

    @property
    def token(self) -> SecretStr: ...

    @property
    def salt(self) -> SecretStr: ...


# How long a token Navidrome refused is not offered to it again: longer than Navidrome's
# login-limit window (20 seconds by default), so that Shijhon's own checks of a stale token
# count once a window at most and cannot lock out a newer sign-in of the same account.
REFUSAL_HOLD = 60.0
# How long the calls waiting with a token get Navidrome's failure to answer the one before
# them (a timeout, an error status, an unreadable answer) without asking again.
UNAVAILABLE_HOLD = 5.0
# The longest a call waits for its turn with a token, and the longest Navidrome may take to
# answer it, every part of the answer included (the HTTP timeouts count each part alone).
TURN_SECONDS = 30.0
CALL_SECONDS = 60.0
_TOKENS_KEPT = 10_000  # idle tokens told apart, per Navidrome (the least recently used go)
_UNAVAILABLE = "Navidrome is temporarily unavailable. Try again later."


def _digest(connection: OwnerAuthorization) -> str:
    """A token's fingerprint, so that the token itself is not kept in another place."""
    parts = (connection.username, connection.token.get_secret_value())
    return hashlib.sha256(
        "\0".join((*parts, connection.salt.get_secret_value())).encode()
    ).hexdigest()


@dataclass
class _Token:
    """What Navidrome answered lately for one saved token, and whose turn it is."""

    refused_at: float | None = None  # the latest refusal still counted
    unavailable_at: float | None = None  # Navidrome's latest failure to answer
    applied: int = -1  # the order of the call whose answer is the one kept
    turn: anyio.Lock = field(default_factory=anyio.Lock)  # one call at a time asks
    users: int = 0  # calls waiting for or taking their turn (never forgotten meanwhile)


class Refusals:
    """What Navidrome answered lately for each saved token, in memory, shared by every
    owner client of one Navidrome (``shared``): Playlists, Downloads and the worker.

    Navidrome gives the same answer (error 40) to a token of an earlier password and to
    any token while its login limit holds (5 failed logins of a username from one address
    within its window, by default), and every refused check counts towards that limit. So:

    - the calls with one token go to Navidrome one at a time, the others waiting for their
      turn: after a password change, the first refusal stops the rest, however recently
      Navidrome accepted the token, so a burst of page loads and song checks costs one
      failed login, not one each;
    - a refused token is not offered again for ``REFUSAL_HOLD`` seconds, so each token
      costs one failed login a minute at most. Shijhon keeps two tokens of an account (the
      saved sign-in and the Downloads copy), which stays below Navidrome's limit and leaves
      the new sign-in's token room to be accepted;
    - when Navidrome fails to answer a call, the calls waiting with that token get that
      failure without asking, for ``UNAVAILABLE_HOLD`` seconds; a call waits for its turn
      ``TURN_SECONDS`` at most, and gets ``CALL_SECONDS`` for its answer;
    - only the answer of the latest call counts: an answer of a call that began before the
      one whose answer is kept changes nothing, whatever either answer was.

    Different tokens (of the same account too) have their own state. It is a local backoff
    only: a restart, or more than ``_TOKENS_KEPT`` idle tokens, forgets it."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self._tokens: OrderedDict[str, _Token] = OrderedDict()
        self._order = itertools.count()

    def _token(self, key: str) -> _Token:
        token = self._tokens.get(key)
        if token is None:
            token = self._tokens[key] = _Token()
            excess = len(self._tokens) - _TOKENS_KEPT
            if excess > 0:
                # The least recently used idle tokens go: never one whose calls wait or ask
                # (its waiters and its answer would part from new callers), nor this one.
                idle = []
                for other, kept in self._tokens.items():
                    if other != key and kept.users == 0:
                        idle.append(other)
                        if len(idle) == excess:
                            break
                for other in idle:
                    del self._tokens[other]
        self._tokens.move_to_end(key)
        return token

    def _held(self, token: _Token) -> SignInRefused | None:
        if token.refused_at is None or self.clock() - token.refused_at >= REFUSAL_HOLD:
            return None
        return SignInRefused()

    def _blocked(self, token: _Token) -> PlaylistError | None:
        if held := self._held(token):
            return held
        if token.unavailable_at is not None and (
            self.clock() - token.unavailable_at < UNAVAILABLE_HOLD
        ):
            return UpstreamUnavailable(_UNAVAILABLE)
        return None

    def held(self, connection: OwnerAuthorization) -> SignInRefused | None:
        """The refusal this token is still held by, if any."""
        token = self._tokens.get(_digest(connection))
        return None if token is None else self._held(token)

    @asynccontextmanager
    async def turn(self, connection: OwnerAuthorization) -> AsyncIterator[int]:
        """A call's turn to offer this token, with the call's order (for ``refused``,
        ``accepted`` and ``unavailable``). Raises the refusal it is held by, or Navidrome's
        failure to answer just now, without asking Navidrome; waits while another call with
        it asks (``TURN_SECONDS`` at most: then Navidrome is taken to be unavailable)."""
        token = self._token(_digest(connection))
        token.users += 1
        try:
            if blocked := self._blocked(token):
                raise blocked
            try:
                with anyio.fail_after(TURN_SECONDS):
                    await token.turn.acquire()
            except TimeoutError:
                raise UpstreamUnavailable(_UNAVAILABLE) from None
            try:
                if blocked := self._blocked(token):  # (the answer the call before had)
                    raise blocked
                yield next(self._order)
            finally:
                token.turn.release()
        finally:
            token.users -= 1

    def _apply(self, connection: OwnerAuthorization, order: int | None) -> _Token | None:
        """The token's state to change for the answer of the call of ``order`` (None: a call
        that began now), or None when a later call's answer is kept already."""
        token = self._token(_digest(connection))
        order = next(self._order) if order is None else order
        if order <= token.applied:
            return None
        token.applied = order
        return token

    def refused(self, connection: OwnerAuthorization, order: int | None = None) -> SignInRefused:
        """Navidrome refused this token (error 40) to the call of ``order``."""
        if token := self._apply(connection, order):
            token.refused_at, token.unavailable_at = self.clock(), None
        return SignInRefused()

    def accepted(self, connection: OwnerAuthorization, order: int | None = None) -> None:
        """Navidrome accepted this token in the call of ``order``."""
        if token := self._apply(connection, order):
            token.refused_at = token.unavailable_at = None

    def unavailable(
        self, connection: OwnerAuthorization, order: int | None = None
    ) -> UpstreamUnavailable:
        """Navidrome did not answer the call of ``order`` (a timeout, an error status or an
        unreadable answer)."""
        if token := self._apply(connection, order):
            token.unavailable_at = self.clock()
        return UpstreamUnavailable(_UNAVAILABLE)


# Kept while a client uses it: clients of one Navidrome made at any time share one record.
_trackers: weakref.WeakValueDictionary[str, Refusals] = weakref.WeakValueDictionary()


def shared(native: NavidromeService) -> Refusals:
    """The one ``Refusals`` of the Navidrome at ``native.base_url``, for every owner client
    of it in this process: they share its login limit."""
    key = str(getattr(native, "base_url", ""))
    tracker = _trackers.get(key)
    if tracker is None:
        tracker = _trackers[key] = Refusals()
    return tracker


class OwnerClient:
    def __init__(self, native: NavidromeService) -> None:
        self.native = native
        self.access = AccessService(native)
        self.http = connect.async_client(native.socket, timeout=30)
        self.refusals = shared(native)

    def refused_lately(self, connection: OwnerAuthorization) -> bool:
        """Whether Navidrome refused this token within the last minute (it is not offered
        to Navidrome again until then)."""
        return self.refusals.held(connection) is not None

    async def aclose(self) -> None:
        await self.http.aclose()

    async def login(self, username: str, password: str, address: str) -> dict[str, Any]:
        try:
            reply = await self.http.post(
                f"{self.native.base_url}/auth/login",
                json={"username": username, "password": password},
                headers={"x-forwarded-for": address, "x-real-ip": address},
            )
            body = reply.json()
            if reply.status_code != 200 or not isinstance(body, dict):
                raise ValueError
            if not isinstance(body.get("username"), str) or (
                body["username"].casefold() != username.casefold()
            ):
                raise ValueError
            if not all(
                isinstance(body.get(k), str) and body[k]
                for k in ("id", "subsonicToken", "subsonicSalt")
            ):
                raise ValueError
            await self.access.personal(body["username"], expected_user_id=body["id"])
            return body
        except (httpx.HTTPError, ValueError, AccessDenied, AccessUnavailable):
            raise PlaylistError(
                "The playlist account could not be connected. Check your password."
            ) from None

    async def principal(self, connection: OwnerAuthorization) -> Principal:
        # Check immutable identity too: a deleted/recreated username is another owner.
        try:
            return await self.access.personal(
                connection.username, expected_user_id=connection.user_id
            )
        except AccessDenied:
            raise PlaylistError("The connected owner cannot access this library.") from None
        except AccessUnavailable:
            raise UpstreamUnavailable(
                "The connected owner's identity could not be verified."
            ) from None

    async def validate(self, connection: OwnerAuthorization) -> None:
        # Credential proof comes before service-account identity/grant work, including
        # when saved authorization was revoked or its username was recreated.
        reply = await self.call(connection, "getUser", [("username", connection.username)])
        user = reply.get("user", {})
        if user.get("username") != connection.username or self.native.library_id not in user.get(
            "folder", []
        ):
            raise PlaylistError("The connected owner cannot access this library.")
        await self.principal(connection)

    async def history_key(self) -> SecretStr:
        """Navidrome's Last.fm API key (its ``LastFM.ApiKey`` setting), read with Shijhon's
        service account.

        The key is the installation's, the same for every account: Navidrome's link route
        gives it to any signed-in account, for its web interface to link Last.fm. So no
        person's sign-in is needed, or used, to read it. The answer's link status and any
        callback token are the service account's own and are not kept. This GET links no
        account and does not contact Last.fm. Only Navidrome's 200 answer counts, and
        nothing of it but the key is returned or logged.
        """
        try:
            reply = await self.native.native("GET", "lastfm/link")
            if reply.status_code != 200:
                raise ValueError
            body = reply.json()
            if not isinstance(body, dict):
                raise ValueError
            key = body.get("apiKey")
            if not isinstance(key, str) or not key.strip() or len(key) > 2048:
                raise ValueError
            return SecretStr(key.strip())
        except (NavidromeError, ValueError):
            raise PlaylistError(
                "Navidrome's Last.fm API key is unavailable. Enable Last.fm in Navidrome "
                "or choose An API key."
            ) from None

    async def call(
        self, connection: OwnerAuthorization, method: str, params: Iterable[tuple[str, str]] = ()
    ) -> dict[str, Any]:
        """One Subsonic call with the saved token. Calls with one token ask one at a time,
        and a token Navidrome refused within the last minute is refused here without asking
        Navidrome (``Refusals``). The whole answer comes within ``CALL_SECONDS``."""
        async with self.refusals.turn(connection) as order:
            try:
                with anyio.fail_after(CALL_SECONDS):
                    return await self._call(connection, method, params, order)
            except TimeoutError:
                raise self.refusals.unavailable(connection, order) from None
            except UpstreamUnavailable:
                # The calls waiting with this token get this failure without asking.
                self.refusals.unavailable(connection, order)
                raise

    async def _call(
        self,
        connection: OwnerAuthorization,
        method: str,
        params: Iterable[tuple[str, str]],
        order: int,
    ) -> dict[str, Any]:
        auth = [
            ("u", connection.username),
            ("t", connection.token.get_secret_value()),
            ("s", connection.salt.get_secret_value()),
            ("v", "1.16.1"),
            ("c", "shijhon-playlists"),
            ("f", "json"),
        ]
        try:
            reply = await self.http.post(
                f"{self.native.base_url}/rest/{method}",
                content=urlencode([*auth, *params]),
                headers={"content-type": "application/x-www-form-urlencoded"},
            )
            if reply.status_code in (401, 403):
                raise PlaylistError("Navidrome rejected the connected owner authorization.")
            if reply.status_code != 200:
                raise UpstreamUnavailable("Navidrome is temporarily unavailable. Try again later.")
            envelope = reply.json()["subsonic-response"]
            if not isinstance(envelope, dict) or envelope.get("status") not in ("ok", "failed"):
                raise ValueError
            if envelope["status"] == "failed":
                error = envelope.get("error")
                if isinstance(error, dict) and error.get("code") == 40:
                    # Wrong username or password for the saved token, or Navidrome's login
                    # limit: the same answer.
                    raise self.refusals.refused(connection, order)
                code = error.get("code") if isinstance(error, dict) else None
                raise ErrorAnswer(
                    "Navidrome could not complete the owner-authenticated request.",
                    code if isinstance(code, int) else None,
                )
            self.refusals.accepted(connection, order)
            return envelope
        except httpx.HTTPError:
            raise UpstreamUnavailable(
                "Navidrome is temporarily unavailable. Try again later."
            ) from None
        except (ValueError, KeyError, TypeError, AttributeError):
            raise UpstreamUnavailable(
                "Navidrome could not complete the owner-authenticated request."
            ) from None

    async def playlist(self, connection: OwnerAuthorization, ident: str) -> dict[str, Any]:
        data: dict[str, Any] = (await self.call(connection, "getPlaylist", [("id", ident)]))[
            "playlist"
        ]
        if data.get("owner") != connection.username:
            raise PlaylistError(
                "Shijhon can only refresh a playlist owned by the connected account."
            )
        return data

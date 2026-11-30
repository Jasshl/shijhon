"""Dashboard sign-in: Navidrome's own login; sessions and CSRF tokens.

- Sign-in posts the username and password to Navidrome's ``/auth/login`` (the web UI's
  login). Sessions bind the immutable user ID; reusable Subsonic authorization may be
  refreshed in the existing private owner record. Passwords are never stored or logged.
- A session is a random cookie; the database keeps its SHA-256 only, with the session's
  CSRF token. Every form carries that token; a POST without it is refused.
- The shared access service checks current identity, role and library grants before
  personal work. Installation routes additionally require current admin rights.
- A session ends 7 days after sign-in, or after 12 hours without use, and when a later
  sign-in of the account (on the dashboard or by an agent) shows that its Navidrome
  password changed since (``signed_in_with``). A session is made in the transaction that
  decides about its sign-in's token epoch, so a sign-in that a password change overtook
  makes none (``Superseded``).
- Sign-in attempts are limited per client address, as the proxy names it for Navidrome
  (``proxy/forwarding.py``): the peer's, or, when the peer is one of ``[server]
  trusted_proxies``, the last address in ``X-Forwarded-For`` that is not a trusted proxy
  (earlier entries are the client's own claims). IPv6 addresses count per /64. The login
  to Navidrome carries that address too, so Navidrome's own login limit (5 in 20 s per
  address) counts each client apart once Navidrome trusts Shijhon.

Sessions and CSRF are these few lines rather than Starlette's ``SessionMiddleware``: that
keeps the session in a signed cookie, so a sign-out or a lost admin right could not end it
on the server, and it needs a signing key to manage. Forms are parsed with the standard
library (``parse_qsl``): only ``application/x-www-form-urlencoded`` is accepted, so
python-multipart would be a dependency for nothing.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import secrets
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import aiosqlite
import httpx
from pydantic import SecretStr

from shijhon.access import AccessDenied, AccessService, Principal
from shijhon.proxy.forwarding import Address
from shijhon.store import Store

SESSION_SECONDS = 7 * 86400
IDLE_SECONDS = 12 * 3600
USE_NOTE_SECONDS = 300.0  # how often a session's use is written down


@dataclass(frozen=True)
class Session:
    token_hash: str
    username: str
    csrf: str
    expires_at: float
    user_id: str = ""
    principal: Principal | None = None

    @property
    def is_admin(self) -> bool:
        return self.principal is not None and self.principal.is_admin


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def same(a: str, b: str) -> bool:
    return bool(a) and bool(b) and hmac.compare_digest(a.encode(), b.encode())


class Sessions:
    def __init__(
        self,
        store: Store,
        *,
        lifetime: float = SESSION_SECONDS,
        idle: float = IDLE_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.lifetime = lifetime
        self.idle = idle
        self.clock = clock

    async def create(
        self, username: str, user_id: str = "", *, db: aiosqlite.Connection | None = None
    ) -> tuple[str, Session]:
        """A new session; ``db``: within that transaction (a sign-in's, which decides about
        its token epoch in the same step)."""
        if db is None:
            async with self.store.transaction() as db:
                return await self.create(username, user_id, db=db)
        token = secrets.token_urlsafe(32)
        now = self.clock()
        session = Session(
            _hash(token), username, secrets.token_urlsafe(32), now + self.lifetime, user_id
        )
        await db.execute(
            "DELETE FROM dashboard_sessions WHERE expires_at <= ? OR used_at <= ?",
            [now, now - self.idle],
        )
        await db.execute(
            "INSERT INTO dashboard_sessions"
            " (token_hash, username, csrf, created_at, expires_at, used_at, user_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            [session.token_hash, username, session.csrf, now, session.expires_at, now, user_id],
        )
        return token, session

    @staticmethod
    async def alive(db: aiosqlite.Connection, token_hash: str) -> bool:
        """Within a transaction: whether the session is still signed in (not ended by a
        sign-out, a lost access or a sign-in after a password change)."""
        async with db.execute(
            "SELECT 1 FROM dashboard_sessions WHERE token_hash = ?", [token_hash]
        ) as cursor:
            return await cursor.fetchone() is not None

    async def get(self, token: str | None) -> Session | None:
        if not token:
            return None
        row = await self.store.fetchone(
            "SELECT token_hash, username, csrf, expires_at, used_at, user_id"
            " FROM dashboard_sessions"
            " WHERE token_hash = ?",
            [_hash(token)],
        )
        if row is None:
            return None
        now = self.clock()
        if float(row["expires_at"]) <= now or float(row["used_at"]) <= now - self.idle:
            await self.end(token)
            return None
        if now - float(row["used_at"]) >= USE_NOTE_SECONDS:
            await self.store.execute(
                "UPDATE dashboard_sessions SET used_at = ? WHERE token_hash = ?",
                [now, row["token_hash"]],
            )
        return Session(
            row["token_hash"],
            row["username"],
            row["csrf"],
            float(row["expires_at"]),
            row["user_id"],
        )

    async def end(self, token: str) -> None:
        await self.store.execute(
            "DELETE FROM dashboard_sessions WHERE token_hash = ?", [_hash(token)]
        )

    async def end_user(self, username: str) -> None:
        await self.store.execute("DELETE FROM dashboard_sessions WHERE username = ?", [username])

    async def end_owner(self, user_id: str) -> None:
        await self.store.execute("DELETE FROM dashboard_sessions WHERE user_id = ?", [user_id])


@dataclass(frozen=True)
class Login:
    outcome: str  # ok | wrong | limited | unreachable
    username: str = ""
    admin: bool = False
    user_id: str = ""
    token: SecretStr = field(default_factory=lambda: SecretStr(""))
    salt: SecretStr = field(default_factory=lambda: SecretStr(""))
    native_token: SecretStr = field(default_factory=lambda: SecretStr(""), repr=False)
    # Navidrome's token epoch for the account (``token_epoch``); None when unknown.
    epoch: int | None = None


async def navidrome_login(
    http: httpx.AsyncClient,
    base_url: str,
    user: str,
    password: str,
    client: Address | None = None,
) -> Login:
    """Check a username and password with Navidrome's own login, for the client at
    ``client`` (its address, which Navidrome's login limit counts once it trusts Shijhon)."""
    named = {"x-forwarded-for": str(client), "x-real-ip": str(client)} if client else {}
    try:
        response = await http.post(
            f"{base_url.rstrip('/')}/auth/login",
            json={"username": user, "password": password},
            headers=named,
        )
    except httpx.HTTPError:
        return Login("unreachable")
    if response.status_code == 401:
        return Login("wrong")
    if response.status_code == 429:
        return Login("limited")
    if response.status_code != 200:
        return Login("unreachable")
    try:
        body: Any = response.json()
    except ValueError:
        return Login("unreachable")
    if not isinstance(body, dict):
        return Login("unreachable")
    name = body.get("username")
    identity = body.get("id")
    if not isinstance(name, str) or not name or not isinstance(identity, str) or not identity:
        return Login("unreachable")
    native = body["token"] if isinstance(body.get("token"), str) else ""
    native = native if len(native) <= 16_384 else ""
    return Login(
        "ok",
        name,
        body.get("isAdmin") is True,
        identity,
        SecretStr(body.get("subsonicToken", "")),
        SecretStr(body.get("subsonicSalt", "")),
        SecretStr(native),
        token_epoch(native, identity),
    )


def token_epoch(native: object, user_id: str) -> int | None:
    """The account's token epoch in the session token Navidrome's ``/auth/login`` answered
    with: Navidrome 0.64.2 raises it with every password change (the change of its own and
    an administrator's reset alike) and puts it in the token's ``ep`` claim, a whole
    number, which it leaves out while it is 0. None when there is no readable token.

    The token comes in Navidrome's own answer to a sign-in it has just checked, server to
    server. It is not verified here (Shijhon has no key to), and only this number is read
    from it: who signed in stays the answer's own ``id``, which the token's ``uid`` claim
    must name (Navidrome 0.64.2 always puts it in). A token without it, or for another ID,
    or unreadable in any way, gives no epoch.
    """
    if not isinstance(native, str) or not native or len(native) > 16_384:
        return None
    try:
        parts = native.split(".")
        if len(parts) != 3:
            return None
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
    except (ValueError, UnicodeError, RecursionError):
        return None
    if not isinstance(claims, dict) or claims.get("uid") != user_id or not user_id:
        return None
    epoch = claims.get("ep", 0)
    if isinstance(epoch, float) and epoch.is_integer():
        epoch = int(epoch)
    if isinstance(epoch, bool) or not isinstance(epoch, int) or not 0 <= epoch < 2**53:
        return None
    return epoch


# Where the token epoch of each account's latest sign-in is kept (``saved_settings``, by
# the account's ID), apart from its saved sign-in: forgetting the playlist settings, which
# deletes that, does not forget which sessions are older than a password change. It is not
# a setting: ``shijhon saved`` neither lists nor clears it (``dashboard.saved``).
EPOCHS = "sign-in-epochs"
# A sign-in that Navidrome answered before a later password change (``Superseded``).
SUPERSEDED = (
    "Your Navidrome password changed while you were signing in. Sign in again with your"
    " current password."
)


class Superseded(Exception):
    """A sign-in whose token epoch is lower than the account's recorded one, while Navidrome
    no longer accepts the session token it answered with: the password changed after
    Navidrome checked this sign-in, and a later sign-in already showed it. It saves
    nothing, ends nothing and makes no session."""


def _kept_epoch(value: object) -> int | None:
    try:
        epoch = json.loads(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return epoch if isinstance(epoch, int) and not isinstance(epoch, bool) else None


async def recorded_epoch(store: Store, user_id: str) -> int | None:
    """The token epoch of the account's latest sign-in, as kept (None: none known)."""
    row = await store.fetchone(
        "SELECT value FROM saved_settings WHERE section=? AND key=?", [EPOCHS, user_id]
    )
    return _kept_epoch(row["value"]) if row else None


async def restore_proof(
    store: Store, access: AccessService, user_id: str, epoch: int | None, native_token: str
) -> int | None:
    """Before the transaction of a verified sign-in (the dashboard's or an agent's): when
    its token epoch is lower than the account's recorded one, whether the lower one counts.

    Navidrome accepts a session token only while its epoch is the account's current one. So
    when Navidrome still accepts the token this sign-in got, its epoch went back (Navidrome
    was restored from a backup): returns the recorded epoch it may replace, which
    ``signed_in_with`` compares again. When Navidrome refuses it, the password changed
    after Navidrome checked this sign-in: ``Superseded``. ``AccessUnavailable`` when
    Navidrome can't be asked. None when there is nothing to prove (no epoch, or none lower
    than the recorded one). The check is one read of the account with that token, which
    Navidrome's limit on failed logins does not count."""
    if epoch is None:
        return None
    kept = await recorded_epoch(store, user_id)
    if kept is None or epoch >= kept:
        return None
    try:
        principal = await access.verify_native(native_token)
    except AccessDenied:
        raise Superseded from None
    if principal.user_id != user_id:
        raise Superseded
    return kept


async def signed_in_with(
    db: aiosqlite.Connection, user_id: str, epoch: int | None, *, restored: int | None = None
) -> bool:
    """Within the transaction of a verified sign-in that saves the account's sign-in (the
    dashboard's or an agent's), which makes its session too: keep its token epoch, and when
    it is higher than the one kept from the account's previous sign-in (its password changed
    in between), end the account's dashboard sessions; all of them are from before it.
    Returns whether they were ended.

    A lower epoch than the kept one is ``Superseded`` (the whole transaction is undone),
    unless ``restore_proof`` showed Navidrome restored (``restored``: the kept epoch it
    compared, still the kept one): then it is kept and ends nothing. Nothing is ended while
    no earlier epoch is known (no sign-in since this was recorded: sessions from before stay
    until a later password change shows), nor for a sign-in whose epoch is unknown (that
    keeps the epoch kept)."""
    if epoch is None:
        return False
    async with db.execute(
        "SELECT value FROM saved_settings WHERE section=? AND key=?", [EPOCHS, user_id]
    ) as cursor:
        row = await cursor.fetchone()
    before = _kept_epoch(row["value"]) if row else None
    if before is not None and epoch < before and before != restored:
        raise Superseded
    await db.execute(
        "INSERT INTO saved_settings(section,key,value,saved_at,saved_by) VALUES (?,?,?,?,?)"
        " ON CONFLICT(section,key) DO UPDATE SET value=excluded.value,"
        " saved_at=excluded.saved_at,saved_by=excluded.saved_by",
        [EPOCHS, user_id, json.dumps(epoch), time.time(), user_id],
    )
    if before is None or epoch <= before:
        return False
    await db.execute("DELETE FROM dashboard_sessions WHERE user_id=?", [user_id])
    return True


def client_key(address: Address | None, peer: str) -> str:
    """Who is signing in, for the limit: the client's address (``forwarding``), IPv6 per
    /64; without one, the peer as it was given."""
    if address is None:
        return peer[:64]
    if address.version == 6:
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return str(address)


class Attempts:
    """At most ``limit`` sign-in attempts within ``window`` seconds per client. At most
    ``clients`` are told apart; past that, new ones share one count."""

    def __init__(
        self,
        limit: int = 5,
        window: float = 60.0,
        clients: int = 10_000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limit, self.window, self.clients, self.clock = limit, window, clients, clock
        self._times: OrderedDict[str, deque[float]] = OrderedDict()  # least recent first

    def allow(self, client: str) -> bool:
        now = self.clock()
        while self._times:
            first = next(iter(self._times.values()))
            if first[-1] > now - self.window:
                break
            self._times.popitem(last=False)  # quiet for a whole window: forgotten
        if client not in self._times and len(self._times) >= self.clients:
            client = "(others)"
        times = self._times.setdefault(client, deque())
        self._times.move_to_end(client)
        while times and times[0] <= now - self.window:
            times.popleft()
        if len(times) >= self.limit:
            return False
        times.append(now)
        return True

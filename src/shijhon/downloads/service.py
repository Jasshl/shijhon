"""A bounded audio worker; native playlist snapshots never become playlist writes."""

from __future__ import annotations

import json
import logging
import re
import secrets
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Literal, Protocol

import aiosqlite
import anyio

from shijhon.delivery.download_first import DownloadFirst
from shijhon.downloads.model import (
    ACTIVE,
    MAX_AGENT_REQUESTS,
    MAX_ENTRIES,
    MAX_PLAYLISTS,
    Authorization,
    ConnectionRequired,
    PreparationError,
    SignInRequired,
    native_id,
)
from shijhon.downloads.repository import Repository
from shijhon.navidrome.client import NavidromeService
from shijhon.playlists.client import OwnerClient
from shijhon.playlists.model import (
    DOWNLOADS_DISCONNECTED,
    NEWER_SIGN_IN,
    NO_SAVED_SIGN_IN,
    REFUSED_FOR_NOW,
    SIGN_IN_AGAIN,
    Connection,
    PlaylistError,
    SignInRefused,
    UpstreamUnavailable,
)
from shijhon.playlists.requests import RequestError
from shijhon.playlists.service import Playlists
from shijhon.store import Store

log = logging.getLogger(__name__)

_READ_AT_ONCE = 500  # songs looked up in one statement
_UNAVAILABLE = "Navidrome is not answering. Try again in a moment."
_CHANGED = "Your sign-in changed while Downloads were connecting. Reload the page and try again."
_LIBRARY_CHANGED = "The configured library changed. Open Downloads to continue there."

# Who asks for the authorization (``Preparation._connection``).
Adopt = Literal["never", "session", "agent"]
# A check, within a transaction, that the request may still take up the account's saved
# sign-in: a dashboard request's session is still signed in (``Dashboard.still_signed_in``).
Guard = Callable[[aiosqlite.Connection], Awaitable[object]]


class Attribution(Protocol):
    """Keeps a preparation's catalog songs to record as the account's activity
    (``CollectionRequests``)."""

    async def pending(
        self, db: aiosqlite.Connection, owner: str, items: Sequence[tuple[str, str]]
    ) -> None: ...

    def notify(self) -> None: ...


class _Stopped(PreparationError):
    """The batch stopped before this song was admitted; no acquisition should start."""


class _Paused(PreparationError):
    """The song's batch pauses with this message until **Resume**, and the song with it."""


class _AgentStopped(_Paused):
    """An unfinished agent job needs explicit reauthorization and resume."""


class Preparation:
    def __init__(
        self,
        store: Store,
        native: NavidromeService,
        download_first: DownloadFirst,
        *,
        playlists: Playlists | None = None,
        workers: int | Callable[[], int] | None = None,
    ) -> None:
        self.repo = Repository(store)
        self.client = OwnerClient(native)
        self.fetcher, self.playlists = download_first, playlists
        self.workers = workers
        self._running: set[int] = set()
        # Prepare, Resume, Retry and Connect downloads, one at a time; they may wait for
        # Navidrome while they hold it.
        self.changes = anyio.Lock()
        # Local steps only, never held while Navidrome is asked: a song taken up by the
        # worker, a disconnect, and a new Downloads copy saved (none while songs of the
        # account are being prepared, ``_idle_owner``).
        self._admit = anyio.Lock()
        self.wake = anyio.Event()
        self._active: Counter[str] = Counter()
        self._last_owner = ""
        self._started = False
        # Keeps the catalog songs a preparation was asked for to record as the account's
        # activity (their albums join its Shijhon library), with the batch.
        self.attribution: Attribution | None = None

    @property
    def max_entries(self) -> int:
        """The longest playlist prepared: as long as an import may be."""
        settings = getattr(self.playlists, "settings", None)
        return int(getattr(settings, "import_max_entries", MAX_ENTRIES))

    @property
    def worker_limit(self) -> int:
        value = self.workers() if callable(self.workers) else self.workers
        if value is None:
            scheduler = getattr(self.fetcher, "bulk", None)
            value = getattr(scheduler, "downloads", 4)
        # An unlimited installation still has a finite number of background tasks.
        return min(1000, max(1, value or 32))

    async def aclose(self) -> None:
        await self.client.aclose()

    def notify(self) -> None:
        self.wake.set()
        self.wake = anyio.Event()

    async def connect(self, owner: str, username: str, *, guard: Guard | None = None) -> None:
        """**Connect downloads**, after a disconnect: take the account's saved sign-in (the
        authorization each dashboard or agent sign-in saves). No password is asked."""
        async with self.changes:
            self._idle_owner(owner)
            row = await self.repo.owner(owner)
            saved = await self._signed_in(owner, username)
            await self._guarded(guard)
            if saved is None:
                raise SignInRequired(NO_SAVED_SIGN_IN)
            await self._check(saved)
            await self._adopt(saved, row["generation"] if row else None, guard)

    async def _guarded(self, guard: Guard | None) -> None:
        """Once the saved sign-in is read, before it is used: the request may still take it
        up. A sign-in after a password change ends the sessions it must in the transaction
        that saves it, so a request that reads that sign-in finds its own session ended."""
        if guard is not None:
            async with self.repo.store.transaction() as db:
                await guard(db)

    async def _adopt(
        self, authorization: Authorization, generation: str | None, guard: Guard | None
    ) -> str:
        """Save a new Downloads copy (``_save``), while no song of the account is being
        prepared: the worker takes up none meanwhile."""
        async with self._admit:
            self._idle_owner(authorization.user_id)
            return await self._save(authorization, generation, guard)

    async def _signed_in(self, owner: str, username: str) -> Authorization | None:
        """The authorization the account's latest sign-in saved, with its token epoch, if
        it has one."""
        if self.playlists is None or not owner:
            return None
        saved = await self.playlists.repo.connection(owner)
        if saved is None or saved.username != username:
            return None
        return Authorization(
            user_id=owner,
            username=username,
            token=saved.token,
            salt=saved.salt,
            epoch=getattr(saved, "epoch", None),
        )

    async def _signed_in_at(
        self, db: aiosqlite.Connection, owner: str, username: str
    ) -> Authorization | None:
        """``_signed_in``, within a transaction."""
        if self.playlists is None or not owner:
            return None
        async with db.execute("SELECT connection FROM playlist_owners WHERE id=?", [owner]) as c:
            row = await c.fetchone()
        saved = Connection.model_validate_json(row["connection"]) if row else None
        if saved is None or saved.username != username:
            return None
        return Authorization(
            user_id=owner, username=username, token=saved.token, salt=saved.salt, epoch=saved.epoch
        )

    async def _check(self, authorization: Authorization) -> None:
        """Navidrome accepts this authorization now, or says why not in plain words."""
        try:
            await self.client.validate(authorization)
        except UpstreamUnavailable:
            raise PreparationError(_UNAVAILABLE) from None
        except SignInRefused as refused:
            raise SignInRequired(str(refused)) from None
        except PlaylistError:
            raise SignInRequired(SIGN_IN_AGAIN) from None

    def _idle_owner(self, owner: str) -> None:
        if self._active[owner]:
            raise PreparationError(
                "Cancel preparation and wait for active songs before changing authorization."
            )

    async def _save(
        self, authorization: Authorization, generation: str | None, guard: Guard | None = None
    ) -> str:
        """Save the Downloads copy, which Navidrome accepted just before (outside this
        transaction), only if nothing changed meanwhile: the account's saved sign-in is
        still this authorization, and the Downloads row is still the one read before
        (``generation``; None: there was none), and the request may still take it up
        (``guard``). So a Forget, a disconnect or a new sign-in in another tab while
        Navidrome was asked is not undone, and a session that sign-in ended takes nothing
        up. Returns the copy's new generation."""
        owner, fresh = authorization.user_id, secrets.token_hex(16)
        async with self.repo.store.transaction() as db:
            if guard is not None:
                await guard(db)
            cursor = await db.execute("SELECT generation FROM audio_owners WHERE id=?", [owner])
            row = await cursor.fetchone()
            cursor = await db.execute("SELECT connection FROM playlist_owners WHERE id=?", [owner])
            source = await cursor.fetchone()
            saved = json.loads(source["connection"]) if source else {}
            if (row["generation"] if row else None) != generation or (
                saved.get("username"),
                saved.get("token"),
                saved.get("salt"),
            ) != (
                authorization.username,
                authorization.token.get_secret_value(),
                authorization.salt.get_secret_value(),
            ):
                raise PreparationError(_CHANGED)
            await db.execute(
                "INSERT INTO audio_owners(id,username,authorization,generation,library_id)"
                " VALUES (?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET"
                " username=excluded.username,authorization=excluded.authorization,"
                " generation=excluded.generation,library_id=excluded.library_id",
                [
                    authorization.user_id,
                    authorization.username,
                    authorization.stored(),
                    fresh,
                    self.client.native.library_id,
                ],
            )
            await db.execute(
                "UPDATE audio_batches SET state='paused',"
                "error='Authorization changed. Resume to continue.'"
                " WHERE owner=? AND state IN ('queued','running')",
                [authorization.user_id],
            )
            await db.execute(
                "UPDATE audio_items SET state='paused' WHERE state='queued' AND batch IN"
                " (SELECT id FROM audio_batches WHERE owner=?)",
                [authorization.user_id],
            )
        return fresh

    async def disconnect(self, owner: str) -> None:
        """Delete the Downloads copy until **Connect downloads**; no check with Navidrome
        (it only takes access away). Refused while songs are being prepared. It never waits
        for Navidrome, also while another account's Prepare does (``_admit``)."""
        async with self._admit:
            self._idle_owner(owner)
            if await self.repo.owner(owner) is None:
                return  # (nothing saved to delete)
            async with self.repo.store.transaction() as db:
                await db.execute(
                    "UPDATE audio_owners SET authorization=NULL,generation=? WHERE id=?",
                    [secrets.token_hex(16), owner],
                )
                await db.execute(
                    "UPDATE audio_batches SET state='paused',error=?"
                    " WHERE owner=? AND state IN ('queued','running')",
                    [DOWNLOADS_DISCONNECTED, owner],
                )
                await db.execute(
                    "UPDATE audio_items SET state='paused' WHERE state='queued' AND batch IN"
                    " (SELECT id FROM audio_batches WHERE owner=?)",
                    [owner],
                )

    async def has_copy(self, owner: str) -> bool:
        """Whether Downloads hold a copy of a sign-in for the account (what Disconnect
        deletes)."""
        row = await self.repo.owner(owner)
        return bool(row and row["authorization"])

    def busy(self, owner: str) -> bool:
        """Whether songs of the account are being prepared now (no disconnect meanwhile)."""
        return self._active[owner] > 0

    async def connection(
        self, owner: str, username: str, *, adopt: bool = False, guard: Guard | None = None
    ) -> Authorization:
        """The authorization the account's playlists are read with, checked with Navidrome
        now, and nothing saved. ``adopt`` (the Downloads page): the Downloads copy, or the
        account's saved sign-in, which is saved at the next **Prepare**, **Resume** or
        **Retry** (a page load changes nothing). Otherwise the copy alone."""
        auth, _ = await self._connection(
            owner, username, adopt="session" if adopt else "never", save=False, guard=guard
        )
        return auth

    async def _connection(
        self,
        owner: str,
        username: str,
        authorize: Callable[[], Awaitable[None]] | None = None,
        *,
        adopt: Adopt = "never",
        save: bool = True,
        guard: Guard | None = None,
    ) -> tuple[Authorization, str]:
        """The authorization to act with for the account's Downloads, checked with
        Navidrome now, and the Downloads generation it is saved under ("" when ``save`` is
        False and it is not the copy).

        - ``never`` (the worker): the Downloads copy alone. A copy known to be from before
          a password change (its token epoch is lower than the saved sign-in's) is not
          offered to Navidrome: work pauses until **Resume**.
        - ``session`` (the person on the dashboard): the copy, or the account's saved
          sign-in at the first use, when the copy is refused or known to be from before a
          password change (as after a password change and a new sign-in), or when the
          configured library changed.
        - ``agent`` (an agent's request, under its grant): a newer saved sign-in whenever
          there is one, else the copy.

        Navidrome refuses a token of an earlier password and, while its login limit holds,
        every token, with one answer; each refused check counts. So a saved sign-in to take
        up is checked first when that saves a check of a copy that may be stale: the copy
        is known to be from before a password change, or was refused within the last
        minute, or this is a page load, or nothing is under way that a new copy would
        pause. A sign-in with the same password (the same epoch) pauses nothing: its copy
        is kept while Navidrome accepts it. ``save`` False (a page load): nothing is saved.
        A disconnect or a Forget is never undone here: only **Connect downloads** does that.
        ``guard``: the request may take up the saved sign-in only while it holds (checked
        once it is read, before Navidrome is asked, and when it is saved).
        """
        row = await self.repo.owner(owner)
        generation = row["generation"] if row else None
        if not owner or (row is not None and not row["authorization"]):
            raise ConnectionRequired(DOWNLOADS_DISCONNECTED)
        copy: Authorization | None = None
        if row is not None:
            copy = Authorization.model_validate_json(row["authorization"])
            if copy.user_id != owner or copy.username != username or row["username"] != username:
                raise PreparationError("Your account changed. Sign out and sign in again.")
        same_library = row is not None and row["library_id"] == self.client.native.library_id
        saved = await self._signed_in(owner, username)
        same = saved is not None and copy is not None and saved.same_token(copy)
        # The saved sign-in this request may take up instead of the copy, or why not.
        candidate: Authorization | None = None
        missing: PreparationError
        if adopt == "never":
            missing = ConnectionRequired(DOWNLOADS_DISCONNECTED)
        elif saved is None:
            missing = SignInRequired(NO_SAVED_SIGN_IN)
        elif adopt == "agent" and same:
            missing = PreparationError(_LIBRARY_CHANGED)  # (the dashboard confirms that)
        else:
            candidate = saved

        async def take(fresh: Authorization) -> tuple[Authorization, str]:
            if save:
                self._idle_owner(owner)
            await self._guarded(guard)
            await self._check(fresh)
            if not save:
                return fresh, ""
            if authorize:
                await authorize()
            return fresh, await self._adopt(fresh, generation, guard)

        if copy is None:  # the first use
            if candidate is None:
                raise missing
            return await take(candidate)
        assert generation is not None
        if not same_library:
            if candidate is None:
                raise PreparationError(_LIBRARY_CHANGED) if adopt == "never" else missing
            return await take(candidate)
        if adopt == "never" and saved is not None and copy.older_than(saved):
            raise SignInRequired(NEWER_SIGN_IN)
        newer = candidate if candidate is not None and not same else None
        if newer is not None and (
            adopt == "agent"
            or copy.older_than(newer)
            or self.client.refused_lately(copy)
            or not save
            or not await self._under_way(owner)
        ):
            return await take(newer)
        try:
            await self._check(copy)
            return copy, generation
        except SignInRequired:
            if newer is not None:
                return await take(newer)
            raise

    async def _under_way(self, owner: str) -> bool:
        """Whether the account has preparation queued or running, which a new Downloads
        copy would pause until **Resume**."""
        return (
            await self.repo.store.fetchone(
                "SELECT 1 FROM audio_batches WHERE owner=? AND state IN ('queued','running')"
                " LIMIT 1",
                [owner],
            )
            is not None
        )

    async def playlists_for(
        self, owner: str, username: str, *, guard: Guard | None = None
    ) -> list[dict[str, Any]]:
        """The account's own playlists, for the person on the Downloads page (nothing is
        saved: ``connection``)."""
        auth = await self.connection(owner, username, adopt=True, guard=guard)
        try:
            reply = await self.client.call(auth, "getPlaylists")
        except PlaylistError:
            raise PreparationError(
                "Your playlists could not be read. Reload the page to try again."
            ) from None
        listing = reply.get("playlists", {}).get("playlist", [])
        if not isinstance(listing, list) or len(listing) > MAX_PLAYLISTS:
            raise PreparationError("The playlist list is too large or could not be read.")
        return [
            {
                "id": native_id(row.get("id")),
                "name": str(row.get("name") or "Playlist")[:300],
                "songCount": row.get("songCount", 0),
            }
            for row in listing
            if isinstance(row, dict) and row.get("owner") == username
        ]

    async def _agent_check(self, creator: str | None, owner: str) -> None:
        if creator is None:
            return
        try:
            if self.playlists is None:
                raise PlaylistError("Unavailable.")
            connection, _grant = await self.playlists.requests.grant(creator, "downloads")
            if connection.user_id != owner:
                raise PlaylistError("Unavailable.")
        except PlaylistError:
            raise _AgentStopped(
                "Agent authorization changed. Reauthorize audio preparation and resume."
            ) from None

    async def prepare(
        self,
        owner: str,
        username: str,
        ident: str,
        *,
        creator: str | None = None,
        idempotency_key: str = "",
        authorize: Callable[[], Awaitable[None]] | None = None,
        guard: Guard | None = None,
    ) -> str:
        """Prepare a native playlist of the account: for the person on the dashboard, or
        for the agent grant ``creator`` (``_connection``)."""
        ident = native_id(ident)
        async with self.changes:
            if creator:
                if not re.fullmatch(r"[A-Za-z0-9_.:-]{8,128}", idempotency_key):
                    raise RequestError(
                        "Use an idempotency key of 8 to 128 letters, digits or _.:-."
                    )
                await self._agent_check(creator, owner)
                replay = await self.repo.replay(creator, idempotency_key)
                if replay:
                    if (replay["owner"], replay["library_id"], replay["playlist_id"]) != (
                        owner,
                        self.client.native.library_id,
                        ident,
                    ):
                        raise RequestError("This preparation key already has different input.", 409)
                    if not replay["batch"]:
                        raise RequestError("The original preparation record was removed.", 410)
                    if authorize:
                        await authorize()
                    if self.attribution is not None:
                        self.attribution.notify()  # its attribution, kept: tried again now
                    return str(replay["batch"])
                count = await self.repo.store.fetchone(
                    "SELECT COUNT(*) AS n FROM audio_agent_requests WHERE owner=?", [owner]
                )
                if count and count["n"] >= MAX_AGENT_REQUESTS:
                    raise PreparationError("This account has reached its agent preparation limit.")
            if authorize:
                await authorize()
            auth, generation = await self._connection(
                owner, username, authorize, adopt="agent" if creator else "session", guard=guard
            )
            try:
                playlist = await self.client.playlist(auth, ident)
            except PlaylistError:
                raise PreparationError("Choose a native playlist owned by your account.") from None
            entries = playlist.get("entry", [])
            limit = self.max_entries
            if not isinstance(entries, list) or len(entries) > limit:
                raise PreparationError(f"Prepare a playlist with at most {limit:,} entries.")
            if playlist.get("id") != ident or playlist.get("songCount", len(entries)) != len(
                entries
            ):
                raise PreparationError("The playlist could not be read completely.")
            snapshot = []
            items: dict[str, dict[str, Any]] = {}
            for position, entry in enumerate(entries):
                if not isinstance(entry, dict):
                    raise PreparationError("The playlist contains an unreadable song.")
                song = native_id(entry.get("id"))
                snapshot.append(song)
                if song in items:
                    items[song]["entries"] += 1
                    continue
                items[song] = {
                    "id": song,
                    "position": position,
                    "entries": 1,
                    "title": str(entry.get("title") or "Song")[:300],
                    "artist": str(entry.get("artist") or "")[:300],
                    "track_ref": None,
                }
            await self._recordings(items)
            await self._agent_check(creator, owner)
            catalog = [("songId", song) for song, item in items.items() if item["track_ref"]]
            attribution, attributed = self.attribution, False
            if attribution is not None and catalog:
                principal = await self.client.principal(auth)
                attributed = principal.can_access(self.client.native.library_id)

            async def also(db: aiosqlite.Connection) -> None:
                if guard is not None:
                    await guard(db)
                if attribution is not None and attributed:
                    await attribution.pending(db, principal.user_id, catalog)

            if authorize:
                await authorize()
            # Only if Downloads still hold the authorization checked above, under the same
            # generation: a Forget or a disconnect meanwhile is not undone (``enqueue``).
            batch = await self.repo.enqueue(
                {
                    "id": owner,
                    "authorization": auth.stored(),
                    "generation": generation,
                    "library_id": self.client.native.library_id,
                },
                playlist,
                list(items.values()),
                snapshot,
                creator=creator,
                idempotency_key=idempotency_key,
                also=also,
            )
            await self.repo.finish(batch)
            self.notify()
            if attribution is not None and attributed:
                attribution.notify()
            return batch

    async def _recordings(self, items: dict[str, dict[str, Any]]) -> None:
        """Each placeholder song's recording (``track_ref``), read some at a time."""
        songs = list(items)
        for start in range(0, len(songs), _READ_AT_ONCE):
            for row in await self.repo.store.fetchall(
                "SELECT song_id,track_ref FROM placeholders"
                " WHERE song_id IN (SELECT value FROM json_each(?))",
                [json.dumps(songs[start : start + _READ_AT_ONCE])],
            ):
                items[row["song_id"]]["track_ref"] = row["track_ref"]

    async def action(
        self,
        owner: str,
        username: str,
        ident: str,
        action: str,
        *,
        creator: str | None = None,
        authorize: Callable[[], Awaitable[None]] | None = None,
        guard: Guard | None = None,
    ) -> None:
        """An action on a batch. A person resuming an agent's batch takes up a saved
        sign-in as a person does, not as the agent would."""
        async with self.changes:
            batch = await self.repo.batch(ident, owner)
            if creator is not None and batch["creator"] != creator:
                raise PreparationError("That preparation batch is unavailable.")
            # A human can stop/remove an agent job, but cannot restart it around its grant.
            if action in ("resume", "retry"):
                await self._agent_check(batch["creator"], owner)
            if authorize:
                await authorize()
            if action == "cancel":
                if batch["state"] not in ("queued", "running", "canceling"):
                    raise PreparationError("This batch is no longer running.")
                async with self.repo.store.transaction() as db:
                    await db.execute(
                        "UPDATE audio_batches SET state='canceling' WHERE id=?", [ident]
                    )
                    await db.execute(
                        "UPDATE audio_items SET state='paused' WHERE batch=? AND state='queued'",
                        [ident],
                    )
                await self.repo.finish(ident)
            elif action == "forget":
                if batch["state"] in ("queued", "running", "canceling"):
                    raise PreparationError(
                        "Cancel and wait for this batch before removing its record."
                    )
                await self.repo.store.execute("DELETE FROM audio_batches WHERE id=?", [ident])
            elif action in ("resume", "retry"):
                if batch["state"] not in ("paused", "canceled", "finished", "complete"):
                    raise PreparationError("Wait for active preparation to finish first.")
                active = await self.repo.store.fetchone(
                    "SELECT id FROM audio_batches WHERE owner=? AND playlist_id=? AND id!=?"
                    " AND state IN ('queued','running','canceling')",
                    [owner, batch["playlist_id"], ident],
                )
                if active:
                    raise PreparationError("This playlist already has an active preparation batch.")
                auth, generation = await self._connection(
                    owner,
                    username,
                    authorize,
                    adopt="agent" if creator else "session",
                    guard=guard,
                )
                if batch["library_id"] != self.client.native.library_id:
                    raise PreparationError("This snapshot belongs to another configured library.")
                try:
                    await self.client.playlist(auth, batch["playlist_id"])
                except PlaylistError:
                    raise PreparationError(
                        "This playlist is no longer owned by your account."
                    ) from None
                await self._agent_check(batch["creator"], owner)
                if authorize:
                    await authorize()
                async with self.repo.store.transaction() as db:
                    # Only if Downloads still hold the authorization checked above, under
                    # the same generation: a Forget or a disconnect meanwhile stays.
                    if guard is not None:
                        await guard(db)
                    await self.repo.holding(db, owner, auth.stored(), generation)
                    await db.execute(
                        "UPDATE audio_items SET state='queued',error='' WHERE batch=? AND state=?",
                        [ident, "failed" if action == "retry" else "paused"],
                    )
                    await db.execute(
                        "UPDATE audio_batches SET state='queued',generation=?,error='' WHERE id=?",
                        [generation, ident],
                    )
                await self.repo.finish(ident)
            else:
                raise PreparationError("That action is unavailable. Reload the page.")
            self.notify()

    async def reconcile(self) -> None:
        """Startup is local-only: completed swaps are found, unfinished work stays paused."""
        async with self.changes:
            await self.repo.store.execute(
                "UPDATE audio_batches SET state='paused',"
                "error='Preparation stopped. Resume to continue.'"
                " WHERE state IN ('queued','running','canceling')"
            )
            await self.repo.store.execute(
                "UPDATE audio_items SET state='paused'"
                " WHERE state IN ('queued','waiting','preparing','fetching','verifying')"
            )
            after = 0
            while rows := await self.repo.store.fetchall(
                "SELECT i.rowid AS marker,i.batch,i.song_id FROM audio_items i"
                " JOIN placeholders p ON p.song_id=i.song_id WHERE i.state='paused'"
                " AND p.state='delivered' AND i.rowid>? ORDER BY i.rowid LIMIT 200",
                [after],
            ):
                for row in rows:
                    after = row["marker"]
                    try:
                        settled = await self.fetcher.settled(row["song_id"])
                    except Exception as exc:
                        log.warning("audio preparation recovery: %s", type(exc).__name__)
                        continue  # interrupted file swaps remain paused until repair succeeds
                    if (
                        settled is not None
                        and settled["state"] == "delivered"
                        and self.fetcher.engine.layout.absolute(settled["path"]).is_file()
                    ):
                        await self.repo.progress(row["batch"], row["song_id"], "available")
            for row in await self.repo.store.fetchall(
                "SELECT id FROM audio_batches WHERE state='paused'"
            ):
                await self.repo.finish(row["id"])

    async def run(self) -> None:
        if self._started:
            raise RuntimeError("the audio preparation worker is already running")
        self._started = True
        try:
            await self.reconcile()
            async with anyio.create_task_group() as group:
                while True:
                    for slot in range(self.worker_limit):
                        if slot not in self._running:
                            self._running.add(slot)
                            group.start_soon(self._slot, slot)
                    wake = self.wake
                    with anyio.move_on_after(0.5):
                        await wake.wait()
        finally:
            self._started = False

    async def _slot(self, slot: int) -> None:
        try:
            await self._worker(slot)
        finally:
            self._running.discard(slot)

    async def _worker(self, slot: int) -> None:
        while slot < self.worker_limit:
            try:
                work = await self._claim()
                if work is not None:
                    await self._work(*work)
                    continue
            except Exception as exc:
                log.warning("audio preparation worker: %s", type(exc).__name__)
            wake = self.wake
            with anyio.move_on_after(1):
                await wake.wait()

    async def _claim(self) -> tuple[dict[str, Any], Authorization] | None:
        """The next queued song, marked waiting, with the Downloads copy to prepare it with.
        Local only, in one transaction: nothing here waits for Navidrome (``_work`` checks
        the copy before any native step), so no lock is held while Navidrome is asked. A
        batch whose copy can't be used (``_copy``) pauses here."""
        async with self._admit:
            async with self.repo.store.transaction() as db:
                # The batch first, then its first queued song: both found by index, however
                # many songs are queued.
                async with db.execute(
                    "SELECT i.*,b.owner,b.generation,b.library_id,b.creator"
                    " FROM audio_batches b JOIN audio_items i ON i.batch=b.id"
                    " WHERE b.id=(SELECT c.id FROM audio_batches c"
                    " WHERE c.state IN ('queued','running') AND EXISTS"
                    " (SELECT 1 FROM audio_items q WHERE q.state='queued' AND q.batch=c.id)"
                    " ORDER BY (c.owner=?),c.created,c.id LIMIT 1)"
                    " AND i.state='queued' ORDER BY i.position LIMIT 1",
                    [self._last_owner],
                ) as cursor:
                    row = await cursor.fetchone()
                if row is None:
                    return None
                item = dict(row)
                try:
                    auth = await self._copy(db, item)
                except PreparationError as exc:
                    await db.execute(
                        "UPDATE audio_batches SET state='paused',error=? WHERE id=?",
                        [str(exc), item["batch"]],
                    )
                    await db.execute(
                        "UPDATE audio_items SET state='paused' WHERE batch=? AND state='queued'",
                        [item["batch"]],
                    )
                    return None
                await db.execute(
                    "UPDATE audio_items SET state='waiting',error='' WHERE batch=? AND song_id=?",
                    [item["batch"], item["song_id"]],
                )
                await db.execute(
                    "UPDATE audio_batches SET state='running' WHERE id=?", [item["batch"]]
                )
            self._active[item["owner"]] += 1
            self._last_owner = item["owner"]
            return item, auth

    async def _copy(self, db: aiosqlite.Connection, item: dict[str, Any]) -> Authorization:
        """Within the claim's transaction: the Downloads copy to prepare ``item`` with, from
        the local records alone. Raises (the batch pauses until **Resume**) when Downloads
        were disconnected, the copy changed since the batch was queued, the library changed,
        or the copy is known to be from before a password change (its token epoch is lower
        than the saved sign-in's): such a copy is never offered to Navidrome."""
        async with db.execute("SELECT * FROM audio_owners WHERE id=?", [item["owner"]]) as cursor:
            owner = await cursor.fetchone()
        if owner is None or not owner["authorization"]:
            raise ConnectionRequired(DOWNLOADS_DISCONNECTED)
        copy = Authorization.model_validate_json(owner["authorization"])
        if copy.user_id != item["owner"] or copy.username != owner["username"]:
            raise PreparationError("Your account changed. Sign out and sign in again.")
        if owner["library_id"] != self.client.native.library_id:
            raise PreparationError(_LIBRARY_CHANGED)
        if owner["generation"] != item["generation"]:
            raise PreparationError("Authorization changed. Resume to continue.")
        saved = await self._signed_in_at(db, item["owner"], owner["username"])
        if saved is not None and copy.older_than(saved):
            raise SignInRequired(NEWER_SIGN_IN)
        return copy

    async def _accessible(self, item: dict[str, Any], auth: Authorization) -> dict[str, Any]:
        """Before each native step of a song (its start, and each stage of its transfer):
        the batch's authority still stands, or the song and its batch pause until **Resume**
        (``_Paused``). The agent's grant stands; Downloads still hold this copy for the
        batch; the copy is not known to be from before a password change (the saved sign-in
        has a higher token epoch: then it is not offered to Navidrome, as in ``_copy``); and
        Navidrome accepts it now."""
        await self._agent_check(item["creator"], item["owner"])
        owner = await self.repo.owner(auth.user_id)
        if (
            owner is None
            or owner["generation"] != item["generation"]
            or owner["authorization"] != auth.stored()
            or owner["library_id"] != item["library_id"]
            or item["library_id"] != self.client.native.library_id
        ):
            raise _Paused("Your sign-in or the library changed. Resume to continue.")
        saved = await self._signed_in(auth.user_id, auth.username)
        if saved is not None and auth.older_than(saved):
            raise _Paused(NEWER_SIGN_IN)
        try:
            await self._check(auth)
        except PreparationError as exc:  # (refused, unavailable, or the account changed)
            raise _Paused(str(exc)) from None
        try:
            answer = await self.client.call(auth, "getSong", [("id", item["song_id"])])
        except SignInRefused:
            raise _Paused(REFUSED_FOR_NOW) from None
        except UpstreamUnavailable:
            raise _Paused(_UNAVAILABLE) from None
        song = answer.get("song", {})
        native = await self.client.native.song(item["song_id"])
        if (
            not isinstance(song, dict)
            or song.get("id") != item["song_id"]
            or not native
            or native.get("libraryId") != item["library_id"]
        ):
            raise PreparationError("This song is unavailable in the configured library.")
        await self._agent_check(item["creator"], item["owner"])
        # Native reads may await while the owner connection is changed.
        fresh = await self.repo.owner(auth.user_id)
        if fresh != owner:
            raise _Paused("Your sign-in or the library changed. Resume to continue.")
        return native

    def _owned_file(self, song: dict[str, Any]) -> bool:
        path = song.get("path")
        if not isinstance(path, str) or not path or song.get("missing"):
            return False
        root = self.fetcher.engine.layout.library_root.resolve()
        file = (root / path).resolve()
        return file.is_relative_to(root) and file.is_file()

    async def _work(self, item: dict[str, Any], auth: Authorization) -> None:
        batch, song, owner = item["batch"], item["song_id"], item["owner"]
        began, stopped = False, False
        try:
            native = await self._accessible(item, auth)
            row = await self.fetcher.settled(song)
            if row is None:
                if not self._owned_file(native):
                    raise PreparationError("The library song's audio file is unavailable.")
            elif row["track_ref"] != item["track_ref"]:
                raise PreparationError("The snapshot's recording changed. Prepare a new snapshot.")
            else:

                async def progress(stage: str) -> None:
                    nonlocal began, stopped
                    if stage in ("preparing", "fetching", "verifying"):
                        await self._accessible(item, auth)
                    # Before its transfer starts - also while it waits again, for its turn
                    # or a paused add-on, after an attempt - a canceled batch stops it.
                    if not began or stage == "waiting":
                        if await self.repo.state(batch, owner) not in ("running", "queued"):
                            stopped = True
                            raise _Stopped("Preparation canceled before this song started.")
                        began = stage in ("preparing", "fetching", "verifying")
                    if stage in ACTIVE:
                        await self.repo.progress(batch, song, stage)

                # A background song: it waits for its turn and for paused add-ons.
                failure = await self.fetcher.ensure(
                    song, auth.username, bulk=True, progress=progress, background=True
                )
                if stopped:
                    raise _Stopped("Preparation canceled before this song started.")
                if failure is not None:
                    raise PreparationError("Audio could not be prepared. Retry this song.")
            await self.repo.progress(batch, song, "available")
        except _Stopped:
            await self.repo.progress(batch, song, "paused")
        except _Paused as exc:  # (an agent's grant too)
            await self.repo.progress(batch, song, "paused")
            await self.repo.pause(batch, str(exc))
        except Exception as exc:
            log.warning("audio preparation song failed: %s", type(exc).__name__)
            error = (
                str(exc)
                if isinstance(exc, PreparationError)
                else "This song could not be verified or prepared."
            )
            await self.repo.progress(batch, song, "failed", error)
        except BaseException:
            with anyio.CancelScope(shield=True):
                await self.repo.progress(batch, song, "paused")
                await self.repo.pause(batch, "Preparation stopped. Resume to continue.")
            raise
        finally:
            self._active[owner] -= 1
            with anyio.CancelScope(shield=True):
                await self.repo.finish(batch)
            self.notify()

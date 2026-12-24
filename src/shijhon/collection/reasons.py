"""The account's favorites, which keep music in its Your library (``policy.levels``): a
favorited song joins as that song, a favorited album whole; a favorited artist adds no
music, and the artists list shows it. Kept in Shijhon's database per account:

- A ``star`` or ``unstar`` that Navidrome accepts through Shijhon - from an app or the
  native website - counts at once (``favorited``).
- Shijhon also reads the account's favorites from Navidrome as that account when its
  apps, the native website or the Collection page read the library, at most once every
  ``interval`` (five minutes): that learns the favorites made before, or past Shijhon.
  A read is ``getStarred2`` in the library's music folder, with the credentials of the
  account's own request or its native sign-in (never kept); it also keeps Navidrome's
  own entry of each favorited artist there (name, sort name, roles, when it was
  favorited), which the artists lists show while Navidrome has it. An account's very
  first read is waited for, up to ``first_wait``; later ones run beside the request that
  started them. An artist starred through Shijhon counts at once, and a read with that
  star's credentials fetches its entry in the background.
- A read counts only whole: an answer that is cut off, refused or not as expected
  changes nothing, and is tried again soon. It is read as it arrives, keeping IDs and
  the artists' entries only, so its size is bounded by ``MAX_BYTES`` alone.

An unstar takes the favorite back, and with it what it kept (unless another reason
holds it). Plays, ratings, playlists and other accounts' choices are no reasons.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urlencode
from xml.sax.handler import ContentHandler, feature_namespaces
from xml.sax.xmlreader import AttributesNSImpl

import anyio
from defusedxml.expatreader import DefusedExpatParser

from shijhon.access import Principal
from shijhon.collection.history import queue_pending
from shijhon.proxy.auth import CREDENTIAL_PARAMS
from shijhon.proxy.params import RestCall
from shijhon.proxy.upstream import Upstream, request_headers
from shijhon.store import Store

log = logging.getLogger(__name__)


class Forgetter(Protocol):
    """Records of accounts kept elsewhere, removed by the removed-account sweep."""

    async def owners(self) -> set[str]: ...

    async def forget(self, owner: str) -> None: ...


FAVORITES_SECONDS = 300.0  # how often an account's favorites are read again, at most
FIRST_WAIT_SECONDS = 5.0  # how long a request waits for an account's first read
RETRY_SECONDS = 30.0  # a read that failed is tried again after this
FORGET_SECONDS = 3600.0  # how often removed accounts' artist entries are looked for
MAX_BYTES = 256 << 20  # one answer with the account's favorites (only IDs are kept)
KINDS = frozenset({"song", "album", "artist"})
SUBSONIC = "http://subsonic.org/restapi"
# What of Navidrome's artist entry the artists list keeps (``artistImageUrl`` names the
# address of the request it came with, so it is left out).
_ARTIST_FIELDS = ("name", "sortName", "starred", "musicBrainzId", "coverArt")
MAX_ITEMS = 500  # IDs of one star or unstar that are recorded
# What a star's parameter names (``id``: whatever the library index says it is).
_KINDS = {"albumId": "album", "artistId": "artist"}
READ_SECONDS = 30.0  # one read of an account's favorites, whole (its credentials go then)
READS_AT_ONCE = 2  # reads of favorites under way at the same time, of all accounts
WAITING = 16  # reads begun or waiting their turn; more accounts are read later

Spawn = Callable[[Callable[[], Coroutine[Any, Any, None]]], bool]


@dataclass
class Favorites:
    """What a whole read found: (kind, ID) pairs, and Navidrome's entries of the artists
    among them (``_ARTIST_FIELDS``, ``roles``)."""

    found: set[tuple[str, str]]
    artists: dict[str, dict[str, Any]] = field(default_factory=dict)


# Reads the account's favorites from Navidrome as the account: what it found, whole.
Starred = Callable[[], Awaitable[Favorites]]


class Reasons:
    def __init__(
        self,
        store: Store,
        library_id: str,
        upstream: Upstream,
        spawn: Spawn,
        *,
        interval: float = FAVORITES_SECONDS,
        first_wait: float = FIRST_WAIT_SECONDS,
    ) -> None:
        self.store, self.library_id, self.upstream, self.spawn = (
            store,
            library_id,
            upstream,
            spawn,
        )
        self.interval, self.first_wait = interval, first_wait
        self._due: dict[str, float] = {}  # owner -> when its favorites are read next
        self._running: dict[str, anyio.Event] = {}
        self._changes: dict[str, int] = {}  # owner -> stars and unstars recorded
        # Owners whose read a star started, until one succeeds: no request waits for it.
        self._detached: set[str] = set()
        self._reading = anyio.CapacityLimiter(READS_AT_ONCE)
        self.read_seconds = READ_SECONDS
        self.reads = 0  # observable in tests
        # Told when favorites were kept to record (``CollectionRequests.notify``).
        self.learned: Callable[[], None] | None = None
        # What else keeps records of accounts, removed with them by the same sweep
        # (``forget_removed``): each has ``owners()`` and ``forget(owner)``.
        self.forgetters: list[Forgetter] = []

    # --- favorites -----------------------------------------------------------------------

    async def favorited(self, owner: str, call: RestCall) -> None:
        """A ``star`` or ``unstar`` Navidrome accepted, as it got it (native IDs). An ``id``
        names a song, an album or an artist: an album or an artist the library index knows
        counts as one, anything else as a song."""
        if call.name not in ("star", "unstar"):
            return
        items = [
            (k, v)
            for k, v in call.params
            if k in ("id", "albumId", "artistId") and 0 < len(v) <= 300
        ]
        if not items:
            return
        self._changes[owner] = self._changes.get(owner, 0) + 1
        entry = False  # an artist (maybe) starred: its entry comes with a read
        async with self.store.transaction() as db:
            for key, value in items[:MAX_ITEMS]:
                if call.name == "unstar":
                    await db.execute(
                        "DELETE FROM collection_favorites WHERE owner_id=? AND library_id=?"
                        " AND item_id=? AND (?='id' OR kind=?)",
                        [owner, self.library_id, value, key, _KINDS.get(key, "")],
                    )
                    continue
                kind = _KINDS.get(key, "song")
                if key == "id":
                    cursor = await db.execute(
                        "SELECT CASE WHEN EXISTS (SELECT 1 FROM collection_tracks"
                        " WHERE library_id=? AND album_id=? AND present=1) THEN 'album'"
                        " WHEN EXISTS (SELECT 1 FROM collection_tracks WHERE library_id=?"
                        " AND artist_id=? AND present=1) THEN 'artist'"
                        " WHEN EXISTS (SELECT 1 FROM collection_tracks WHERE library_id=?"
                        " AND song_id=?) THEN 'song' END",
                        [self.library_id, value, self.library_id, value, self.library_id, value],
                    )
                    found = await cursor.fetchone()
                    # Unknown here (an artist credited on no song, say): a song until the
                    # read says what it is.
                    entry = entry or not found or found[0] is None
                    kind = str(found[0]) if found and found[0] else "song"
                entry = entry or kind == "artist"
                await db.execute(
                    "INSERT OR IGNORE INTO collection_favorites VALUES (?,?,?,?)",
                    [owner, self.library_id, kind, value],
                )
        if entry and call.name == "star":
            # Read in the background with the star's own credentials (no request waits,
            # nor for a retry of it).
            self._due.pop(owner, None)
            self._detached.add(owner)
            read = _read_call(call, self.library_id)
            await self.due_with(owner, lambda: self._getstarred(read), wait=False)

    async def due(self, principal: Principal, call: RestCall) -> None:
        """A verified app request of this account reads the library: its favorites are
        read when due, with that request's credentials (``getStarred2``)."""
        read = _read_call(call, self.library_id)
        await self.due_with(principal.user_id, lambda: self._getstarred(read))

    def native(self, sign_in: Callable[[], Awaitable[tuple[str, str]]]) -> Starred:
        """A read with the account's verified native sign-in (``sign_in``: its user name and
        JWT), as the website's own Subsonic requests are made."""

        async def starred() -> Favorites:
            username, token = await sign_in()
            # A form, so that the token is in no request line (nor any log of one).
            form = urlencode(
                [
                    ("u", username),
                    ("jwt", token),
                    ("v", "1.16.1"),
                    ("c", "shijhon"),
                    ("f", "xml"),
                    ("musicFolderId", self.library_id),
                ]
            ).encode()
            call = RestCall.build(
                "getStarred2",
                "POST",
                b"/rest/getStarred2",
                b"",
                [(b"content-type", b"application/x-www-form-urlencoded")],
                form,
            )
            return await self._getstarred(call)

        return starred

    async def due_with(self, owner: str, starred: Starred, *, wait: bool = True) -> None:
        """Read the account's favorites with ``starred`` - as the account, with the
        credentials or native sign-in of its own verified request - when they are due:
        beside the request, unless they were never read (then waited for, up to
        ``first_wait``). A read is bounded as a whole (``read_seconds``); a few run at a
        time, and while many accounts wait, more are read later."""
        now = time.monotonic()
        if owner in self._running or now < self._due.get(owner, 0.0):
            return
        if len(self._running) >= WAITING:
            return  # read at one of its later requests
        # Admitted and reserved before anything is awaited: requests of many accounts at
        # once cannot all pass the admission check.
        done = anyio.Event()
        self._running[owner] = done
        self._due[owner] = now + self.interval
        spawned = False
        try:
            first = (
                wait
                and owner not in self._detached
                and not await self.store.fetchone(
                    "SELECT 1 FROM collection_favorites_read WHERE owner_id=? AND library_id=?",
                    [owner, self.library_id],
                )
            )
            spawned = self.spawn(lambda: self._run(owner, starred, done))
        finally:
            if not spawned:  # failed, canceled or stopping: the reservation goes
                self._running.pop(owner, None)
                self._due.pop(owner, None)
                done.set()
        if first:
            with anyio.move_on_after(self.first_wait):
                await done.wait()

    async def _run(self, owner: str, starred: Starred, done: anyio.Event) -> None:
        """One admitted read, bounded as a whole; its reservation ends with it."""
        try:
            with anyio.fail_after(self.read_seconds):
                async with self._reading:
                    await self._read(owner, starred)
        except Exception as exc:
            log.info("favorites not read: %s", type(exc).__name__)
            self._due[owner] = time.monotonic() + min(self.interval, RETRY_SECONDS)
        finally:
            self._running.pop(owner, None)
            done.set()

    async def forget_removed(self, removed: Callable[[str], Awaitable[bool]]) -> None:
        """Every ``FORGET_SECONDS``: what is kept of an account Navidrome no longer has
        (``removed``: its own answer) goes (``forget_once``)."""
        while True:
            await anyio.sleep(FORGET_SECONDS)
            await self.forget_once(removed)

    async def forget_once(self, removed: Callable[[str], Awaitable[bool]]) -> int:
        """The artist favorites and Navidrome's entries of them, and what the
        ``forgetters`` keep (each person's taste), of each account Navidrome no longer has.
        One it could not answer for stays, until it can. How many accounts went."""
        rows = await self.store.fetchall(
            "SELECT DISTINCT owner_id FROM collection_artist_stars WHERE library_id=?",
            [self.library_id],
        )
        owners = {str(row["owner_id"]) for row in rows}
        for forgetter in self.forgetters:
            try:
                owners |= await forgetter.owners()
            except Exception as exc:
                log.info("accounts not listed: %s", type(exc).__name__)
        went = 0
        for owner in sorted(owners):
            try:
                gone = await removed(owner)
            except Exception as exc:
                log.info("account not checked: %s", type(exc).__name__)
                continue
            if not gone:
                continue
            went += 1
            # (Its entries go with its artist favorites, by trigger.)
            await self.store.execute(
                "DELETE FROM collection_favorites WHERE owner_id=? AND library_id=?"
                " AND kind='artist'",
                [owner, self.library_id],
            )
            await self.store.execute(
                "DELETE FROM collection_artist_stars WHERE owner_id=? AND library_id=?",
                [owner, self.library_id],
            )
            for forgetter in self.forgetters:
                await forgetter.forget(owner)
        return went

    async def _getstarred(self, call: RestCall) -> Favorites:
        """``getStarred2`` (XML) read as it arrives, counted only when the whole answer
        came (``_Starred``)."""
        headers = [
            (k, v) for k, v in request_headers(call.headers) if k.lower() != b"accept-encoding"
        ]
        response = await self.upstream.send(
            call.http_method, call.raw_path, call.query, headers, call.body
        )
        try:
            if response.status_code != 200:
                raise ValueError(f"Navidrome answered {response.status_code}")
            starred = _Starred()
            # Navidrome's own answer, read without DTDs or entities.
            parser = DefusedExpatParser(forbid_dtd=True)
            parser.setFeature(feature_namespaces, True)
            parser.setContentHandler(starred)
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > MAX_BYTES:
                    raise ValueError("the favorites answer exceeds its budget")
                parser.feed(chunk)
            parser.close()  # (a cut-off answer is not well-formed: it fails here)
        finally:
            await response.aclose()
        if not starred.whole:
            raise ValueError("no favorites in Navidrome's answer")
        return Favorites(starred.found, starred.artists)

    async def _read(self, owner: str, starred: Starred) -> None:
        changes = self._changes.get(owner, 0)
        self.reads += 1
        found = await starred()
        if not await self._learn(owner, changes, found):
            # A star or unstar came while Navidrome was read: read again at the next
            # request (not a failure).
            self._due.pop(owner, None)
            return
        self._detached.discard(owner)
        await self.store.execute(
            "INSERT INTO collection_favorites_read VALUES (?,?,?)"
            " ON CONFLICT(owner_id,library_id) DO UPDATE SET read_at=excluded.read_at",
            [owner, self.library_id, time.time()],
        )

    async def _learn(self, owner: str, changes: int, got: Favorites) -> bool:
        """A whole read counted: the favorites become what Navidrome listed. False when a
        star or unstar came meanwhile (nothing changed)."""
        rows = got.found
        async with self.store.transaction() as db:
            if self._changes.get(owner, 0) != changes:
                return False
            cursor = await db.execute(
                "SELECT kind,item_id FROM collection_favorites WHERE owner_id=? AND library_id=?",
                [owner, self.library_id],
            )
            known = {(str(r[0]), str(r[1])) for r in await cursor.fetchall()}
            # A favorite is the account's activity too: one Shijhon had not seen (made at
            # Navidrome, or before) is kept to record (``CollectionRequests.drain``), as
            # any other action's songs are.
            learned = sorted(rows - known)
            await queue_pending(
                db,
                owner,
                self.library_id,
                [
                    ("albumId" if kind == "album" else "songId", item)
                    for kind, item in learned
                    if kind != "artist"
                ],
                limit=None,  # every one: the next read no longer sees them as new
            )
            # What changed only: the albums of favorites decide the account's selection,
            # and this read comes round every few minutes, mostly finding the same ones.
            await db.executemany(
                "DELETE FROM collection_favorites WHERE owner_id=? AND library_id=?"
                " AND kind=? AND item_id=?",
                [(owner, self.library_id, kind, item) for kind, item in sorted(known - rows)],
            )
            await db.executemany(
                "INSERT OR IGNORE INTO collection_favorites VALUES (?,?,?,?)",
                [(owner, self.library_id, kind, item) for kind, item in learned],
            )
            # Navidrome's entries of the artists in the library's folder, as it gave them
            # (an artist it no longer has there went with its favorite above).
            await db.executemany(
                "INSERT INTO collection_artist_stars VALUES (?,?,?,?) ON CONFLICT"
                " DO UPDATE SET entry=excluded.entry WHERE entry IS NOT excluded.entry",
                [
                    (owner, self.library_id, ident, json.dumps(entry, sort_keys=True))
                    for ident, entry in sorted(got.artists.items())
                ],
            )
        if learned and self.learned is not None:
            self.learned()
        return True


class _Starred(ContentHandler):
    """A ``getStarred2`` answer's favorites: (kind, ID) pairs, and what the artists list
    keeps of each artist's entry. ``whole``: the answer ended, and it was a successful
    one with its favorites. A favorite without an ID fails the read. Elements of other
    namespaces are no favorites (Navidrome's, or none: the older form)."""

    def __init__(self) -> None:
        super().__init__()
        self.path: list[str] = []
        self.found: set[tuple[str, str]] = set()
        self.artists: dict[str, dict[str, Any]] = {}
        self.listed = self.whole = False
        self.artist: dict[str, Any] | None = None
        self.text: list[str] | None = None

    def startElementNS(self, name: tuple[str | None, str], qname: Any, attrs: Any) -> None:
        uri, local = name
        self.path.append(local if uri in (SUBSONIC, None) else "")
        values = dict(attrs.items()) if isinstance(attrs, AttributesNSImpl) else {}
        attribute = {key: value for (space, key), value in values.items() if space is None}
        path = self.path
        if len(path) == 1:
            if path != ["subsonic-response"] or attribute.get("status") != "ok":
                raise ValueError("Navidrome did not list the favorites")
        elif len(path) == 2 and path[1] == "starred2":
            self.listed = True
        elif len(path) == 3 and path[1] == "starred2" and local in KINDS and path[2]:
            ident = attribute.get("id", "")
            if not 0 < len(ident) <= 300:
                raise ValueError("a favorite without a valid ID")
            self.found.add((local, ident))
            if local == "artist":
                self.artist = self.artists[ident] = {
                    k: attribute[k] for k in _ARTIST_FIELDS if attribute.get(k)
                }
        elif len(path) == 4 and path[2] == "artist" and local == "roles" and path[3]:
            self.text = []

    def characters(self, content: str) -> None:
        if self.text is not None:
            self.text.append(content)

    def endElementNS(self, name: tuple[str | None, str], qname: Any) -> None:
        depth = len(self.path)
        self.path.pop()
        if depth == 4 and self.text is not None and self.artist is not None:
            role = "".join(self.text).strip()
            if role:
                roles = self.artist.setdefault("roles", [])
                roles.append(role)
                roles.sort()  # (Navidrome's order of them varies)
            self.text = None
        elif depth == 3:
            self.artist = None
        elif depth == 1:
            self.whole = self.listed


def _read_call(call: RestCall, library_id: str) -> RestCall:
    """``getStarred2`` of the library's music folder, with the credentials of the
    account's own request: Navidrome lists the artists it has there."""
    params = [(k, v) for k, v in call.params if k in CREDENTIAL_PARAMS or k in ("v", "c")]
    params += [("f", "xml"), ("musicFolderId", library_id)]
    headers = [
        (k, v)
        for k, v in call.headers
        if k.lower() not in (b"range", b"content-length", b"content-type")
    ]
    return RestCall.build(
        "getStarred2", "GET", b"/rest/getStarred2", urlencode(params).encode(), headers, None
    )

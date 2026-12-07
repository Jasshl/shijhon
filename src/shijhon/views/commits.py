"""Commits: a catalog ID used for anything beyond viewing is materialized
first and rewritten to its native Navidrome ID; then the request continues as usual
(forwarded, or intercepted as placeholder audio).

A commit on a song or an album materializes the **whole release**: a library
album never shows only the committed tracks, and warm-ahead finds the next tracks.
Catalog-only albums get the catalog's cover image. Concurrent commits of one release
materialize it once (a lock per release and a re-check of the database). A catalog artist
has a native equivalent only once Navidrome knows an artist of that name.

Commit on playing, not on fetching ahead: a plain ``stream`` of a catalog song
that is not in the library is served from the add-ons (``play``) and commits nothing -
clients fetch songs they may never play. The client's "now playing" report (``scrobble``,
``reportPlayback``) commits it, as do the other actions. Requests that need the
placeholder (another format, a lower bitrate, an offset, downloads, transcoding, the
jukebox) still commit first.

A saved play queue commits only the album of its current song; other catalog songs
not in the library are left out of the queue Navidrome keeps, until they are played.

An owned album shown complete before its fill: committing a catalog song or album
of its release fills that album - never a second, catalog copy - and an action on the
album itself (a star, a rating, a share of its ID) fills it too. A track of the release
owned in another album plays that owned song until the fill.

The daily cap on adding (``placeholders/daily_cap.py``): what a request adds is added
for its account - except the songs that complete an owned album shown complete, which count
for nobody (``counted``). The places for every other release it would add are taken in one
step before its first write - with those of the old IDs it uses (``cleanup.OldIds``, which
takes them all) - so a request adds all its releases or none: one that does not fit is
answered with an error, nothing written. A plain ``stream`` commits nothing and so plays as ever.

No work where it would be wasted: removing a star or a rating from something that is not
in the library changes nothing; a rating Navidrome refuses (outside 0-5) commits nothing
and gets Navidrome's own error; jukebox commands go through only when the jukebox is on;
album and artist downloads with catalog tracks are refused anyway.
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any, Protocol

import anyio

from shijhon.catalog.artwork import raster_type
from shijhon.catalog.base import Catalog, CatalogError
from shijhon.catalog.model import CatalogRef, CatalogRelease, CatalogTrack, artwork_url
from shijhon.fill.fills import ChoiceRefused
from shijhon.locks import KeyedLocks
from shijhon.matching.normalize import fold
from shijhon.navidrome.client import NavidromeError, NavidromeService
from shijhon.placeholders.daily_cap import CATEGORY, MESSAGE, adding_for_request, reached
from shijhon.placeholders.engine import MaterializeError, PlaceholderEngine
from shijhon.proxy.app import Forward, Handler, HandlerResult, RequestContext
from shijhon.proxy.params import RestCall, rating
from shijhon.proxy.responses import callback_refused, subsonic_error, subsonic_ok
from shijhon.views.ids import CatalogId
from shijhon.views.virtual import NOT_FOUND, Materialized, rewrite

log = logging.getLogger(__name__)


class _Quiet:
    """One log line per message and minute (a client retrying an error at once would
    repeat it)."""

    def __init__(self, seconds: float = 60.0) -> None:
        self.seconds = seconds
        self._last: dict[str, float] = {}

    def note(self, message: str) -> None:
        now = time.monotonic()
        if now - self._last.get(message, -self.seconds) >= self.seconds:
            self._last[message] = now
            if len(self._last) > 1000:
                self._last = {k: v for k, v in self._last.items() if now - v < self.seconds}
            log.info("%s", message)


# Subsonic methods that commit, and the parameters that may carry catalog IDs.
COMMITS: dict[str, tuple[str, ...]] = {
    "stream": ("id",),
    "download": ("id",),
    "getTranscodeDecision": ("mediaId",),
    "getTranscodeStream": ("mediaId",),
    "jukeboxControl": ("id",),
    "star": ("id", "albumId", "artistId"),
    "unstar": ("id", "albumId", "artistId"),
    "setRating": ("id",),
    "scrobble": ("id",),
    "reportPlayback": ("mediaId",),
    "createPlaylist": ("songId",),
    "updatePlaylist": ("songIdToAdd",),
    "savePlayQueue": ("id", "current"),
    "savePlayQueueByIndex": ("id",),
    "createBookmark": ("id",),
    "createShare": ("id",),
}
_PARALLEL = 4  # releases materialized at the same time for one request
REFUSED_DOWNLOAD = "downloading a whole album or artist with catalog tracks is not supported"


# (call, context, catalog song, the tags its placeholder will have - computed beside the
# play: None when not to be had) -> the song served from the add-ons; None: commit first
CatalogPlay = Callable[..., Awaitable[HandlerResult]]
ComingTags = Callable[[], Awaitable[str | None]]
# A stream's start noted for its song's key, as soon as its caller is known (before the
# catalog is asked): how it compares with the client's other starts.
Begin = Callable[[RestCall, RequestContext, str], Awaitable[None]]
# A request that may start a song came (before any lookup): the client's later starts
# wait for it to be noted.
Arriving = Callable[[RestCall, RequestContext], None]
_QUEUES = ("savePlayQueue", "savePlayQueueByIndex")
# Actions on an owned album's own ID that fill it when it is shown complete.
_ALBUM_ACTIONS: dict[str, tuple[str, ...]] = {
    "star": ("id", "albumId"),
    "setRating": ("id",),
    "createShare": ("id",),
}


class OwnedAlbums(Protocol):
    """Owned albums shown complete before their fill (``fill.fills.Fills``)."""

    async def pending(self, album_id: str) -> bool: ...

    async def backed(self, release_ref: str, track: CatalogRef) -> str | None: ...

    async def first_use(self, release: CatalogRelease, trigger: str) -> str | None: ...

    async def saved_release(self, release_ref: str) -> CatalogRelease | None: ...

    async def owner(self, release_ref: str) -> str | None: ...

    async def exact(self, release_ref: str) -> str | None: ...

    async def exact_song(self, release_ref: str, track: CatalogRef) -> str | None: ...

    async def matched_release(self, release: CatalogRelease) -> CatalogRelease | None: ...

    async def fill_album(self, album_id: str, trigger: str) -> object: ...

    async def claims(self, release: CatalogRelease) -> bool: ...


class CommitError(Exception):
    def __init__(
        self,
        code: int,
        message: str,
        *,
        category: str = "library_preparation",
        item: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.category = category
        self.item = item
        # The other items of the same request that were refused (``natives``).
        self.also: list[CommitError] = []


class Commits:
    def __init__(
        self,
        catalog: Catalog | None,
        engine: PlaceholderEngine,
        navidrome: NavidromeService,
        materialized: Materialized,
        *,
        artwork_size: int = 1200,
        jukebox_enabled: Callable[[], Awaitable[bool]] | None = None,
        server: Callable[[], dict[str, object]] = dict,
        play: CatalogPlay | None = None,
        begin: Begin | None = None,
        arriving: Arriving | None = None,
        committed: Callable[[], None] | None = None,
    ) -> None:
        self.catalog = catalog
        self.engine = engine
        self.navidrome = navidrome
        self.materialized = materialized
        self.artwork_size = artwork_size
        self.jukebox_enabled = jukebox_enabled
        self.server = server  # Navidrome's envelope fields for Shijhon's own answers
        self.play = play
        self.begin = begin
        self.arriving = arriving
        self.committed = committed  # after a release was added (the library changed)
        # A verified caller's successful explicit request, including reuse of an
        # existing native item. Kept separate from release-wide materialization.
        self.requested: (
            Callable[[RestCall, RequestContext, HandlerResult], Awaitable[HandlerResult]] | None
        ) = None
        self.owned: OwnedAlbums | None = None  # owned albums shown complete
        self._locks = KeyedLocks()
        self._errors = _Quiet()  # errors answered to clients, in the log
        self.materializations = 0  # observable in tests

    def wrap(self, method: str, inner: Handler | None) -> Handler:
        """The handler for ``method``: commit catalog IDs, then ``inner`` (if any)."""
        keys = set(COMMITS[method])

        async def handle(call: RestCall, ctx: RequestContext) -> HandlerResult:
            if (ctx.head and method != "stream") or callback_refused(call):
                return await inner(call, ctx) if inner is not None else None
            if method == "setRating" and rating(call) is None:
                return None  # a rating Navidrome refuses: its own error, nothing committed
            wanted = {v for k, v in call.params if k in keys and CatalogId.parse(v)}
            if not wanted:
                # (With catalog items: once their places are taken, ``_commit``.)
                await self._fill_albums(method, call, ctx)
                result = await inner(call, ctx) if inner is not None else None
                return await self.requested(call, ctx, result) if self.requested else result
            if (caller := await ctx.caller()) is None:
                return None  # Navidrome answers with its own credential error
            try:
                # What this request adds to the library is added for its account.
                with adding_for_request(ctx.kept, caller.username):
                    result = await self._commit(method, keys, wanted, call, ctx, inner)
            except CommitError as exc:
                # A client (a play) may wait on this answer for good: always in the log.
                self._errors.note(
                    f"{method} of a catalog item answered with an error: {exc.message}"
                )
                return subsonic_error(call, exc.code, exc.message, self.server())
            except Exception as exc:  # never a 500 for a catalog item
                log.warning("commit failed: %s", type(exc).__name__)
                return subsonic_error(call, 0, "catalog item unavailable", self.server())
            return await self.requested(call, ctx, result) if self.requested else result

        return handle

    async def _commit(
        self,
        method: str,
        keys: set[str],
        wanted: set[str],
        call: RestCall,
        ctx: RequestContext,
        inner: Handler | None,
    ) -> HandlerResult:
        if method == "jukeboxControl" and (
            call.get("action") not in ("set", "add")
            or (self.jukebox_enabled is not None and not await self.jukebox_enabled())
        ):
            # Nothing to commit. The jukebox's own handler answers: while the jukebox is off,
            # Navidrome's 501 by Shijhon itself - never a forward.
            return await inner(call, ctx) if inner is not None else None
        if method == "download" and any(_kind(v) != "tr" for v in wanted):
            return subsonic_error(call, 0, REFUSED_DOWNLOAD, self.server())
        if method == "unstar" or (method == "setRating" and rating(call) == 0):
            return await self._remove(keys, wanted, call)
        if method == "stream" and len(wanted) == 1:
            played = await self._play(next(iter(wanted)), call, ctx)
            if played is not None:
                return played
        if ctx.head:
            # A plain catalog probe still uses the read-only play path above.
            # A probe that needs materialization never creates placeholders.
            mapping = {}
            for text in wanted:
                cid = CatalogId.parse(text)
                if cid is None or cid.kind != "tr":
                    return None
                native = await self.materialized.song(cid.ref)
                if native is None:
                    return None
                mapping[text] = native
            committed = rewrite(call, keys, mapping)
            if inner is not None and (result := await inner(committed, ctx)) is not None:
                return result
            return Forward(committed)
        if method in _QUEUES:
            committed = await self._queue(method, keys, wanted, call)
        else:
            async with self._places(wanted):
                # The request's owned albums are filled once its catalog items have their
                # places: a fill takes its own, and never one of theirs.
                await self._fill_albums(method, call, ctx)
                committed = rewrite(call, keys, await self.natives(wanted, method))
        if inner is not None and (result := await inner(committed, ctx)) is not None:
            return result
        return Forward(committed)

    async def _play(self, text: str, call: RestCall, ctx: RequestContext) -> HandlerResult:
        """A catalog song not in the library yet, played: from the add-ons, without a
        commit (``play``). None: commit first, as for any other request."""
        cid = CatalogId.parse(text)
        if self.play is None or cid is None or cid.kind != "tr":
            return None
        if self.arriving is not None:
            self.arriving(call, ctx)
        if await self.materialized.song(cid.ref) is not None:
            return None  # in the library: the native song
        if self.begin is not None:
            await self.begin(call, ctx, str(cid.ref))
        track: CatalogTrack = await self._fetch(lambda c: c.song(cid.ref.id), cid)
        if track.album is not None and self.owned is not None:
            song = await self.owned.backed(str(track.album), cid.ref)
            if song is None:  # an owned album that has every song of the release
                song = await self.owned.exact_song(str(track.album), cid.ref)
            if song is not None:  # owned in another album of the release, or that song
                return Forward(rewrite(call, {"id"}, {text: song}))
        return await self.play(call, ctx, track, tags=self._coming(track, cid))

    def _coming(self, track: CatalogTrack, cid: CatalogId) -> ComingTags | None:
        """How the tags the song's placeholder will have are computed for a play that
        begins before its commit (its file is served in that form from the start): from
        the release the commit takes (the same catalog request, cached), with the function
        the commit writes them with (``PlaceholderEngine.coming_tags``). None of them for
        a song of another catalog, one without an album, or a release that would complete
        an owned album (its album tags are that album's files')."""
        album = track.album
        catalog = None if album is None else self._catalog(album.catalog, None)
        if album is None or catalog is None:
            log.info(
                "a catalog song played before its commit is served as the add-on sends it: %s",
                "the catalog named no album for it" if album is None else "another catalog's",
            )
            return None

        async def coming() -> str | None:
            release = await catalog.album(album.id)
            if self.owned is not None and await self.owned.claims(release):
                return None
            return await self.engine.coming_tags(release, cid.ref)

        return coming

    async def _fill_albums(self, method: str, call: RestCall, ctx: RequestContext) -> None:
        """``_album_action`` for the methods that have one; whatever fails, the action
        goes on (never a 500 for the fill)."""
        if method not in _ALBUM_ACTIONS or self.owned is None:
            return
        try:
            await self._album_action(method, call, ctx)
        except Exception as exc:
            if reached(exc):  # the account's daily cap: the album stays as it is
                log.info("fill on first use (%s): %s", method, exc)
            else:
                log.warning("fill on first use (%s) failed: %s", method, type(exc).__name__)
                log.debug("fill on first use (%s) failed", method, exc_info=True)

    async def _album_action(self, method: str, call: RestCall, ctx: RequestContext) -> None:
        """A star, rating or share of an owned album shown complete: it is filled
        first. A failed fill - whatever the error - leaves the album as it is; the action
        goes on (the album keeps its ID)."""
        assert self.owned is not None
        if method == "setRating" and not rating(call):
            return
        keys = _ALBUM_ACTIONS[method]
        albums = {v for k, v in call.params if k in keys and "." not in v and v}
        if not albums or (caller := await ctx.caller()) is None:
            return
        with adding_for_request(ctx.kept, caller.username):
            for album_id in sorted(albums):
                if await self.owned.pending(album_id):
                    await self.owned.fill_album(album_id, method)

    async def _queue(
        self, method: str, keys: set[str], wanted: set[str], call: RestCall
    ) -> RestCall:
        """Commit the album of the queue's current song only. Catalog songs not in
        the library are left out of the queue Navidrome keeps (they get in once played)."""
        ids = call.getall("id")
        current = _current(method, call, ids)
        cid = CatalogId.parse(current)
        if current in wanted and cid is not None and cid.kind == "tr":
            await self.native(cid, method)  # a failure is the client's error: its old queue stays
        mapping: dict[str, str] = {}
        for text in wanted:
            item = CatalogId.parse(text)
            assert item is not None
            native = await self.materialized.song(item.ref) if item.kind == "tr" else None
            if native is not None:
                mapping[text] = native

        def kept(value: str) -> bool:
            return value not in wanted or value in mapping

        left_out = sum(1 for v in ids if not kept(v))
        if left_out:
            log.info(
                "play queue: left out %d catalog song(s) not in the library yet (of %d)",
                left_out,
                len(ids),
            )
        index: str | None = None
        position = _index(call)
        if method == "savePlayQueueByIndex" and position is not None and position < len(ids):
            # The current song is kept (it was committed): its place among the kept ones.
            index = str(sum(1 for v in ids[:position] if kept(v)))

        def change(key: str, value: str) -> str | None:
            if key == "currentIndex" and index is not None:
                return index
            return mapping.get(value) if key in keys else None

        return call.rewritten(change, drop=lambda k, v: k in keys and not kept(v))

    async def _remove(self, keys: set[str], wanted: set[str], call: RestCall) -> HandlerResult:
        """Unstar, or clear a rating: only items in the library can carry either."""
        mapping: dict[str, str] = {}
        for text in wanted:
            cid = CatalogId.parse(text)
            assert cid is not None
            if cid.kind == "tr":
                native = await self.materialized.song(cid.ref)
            elif cid.kind == "al":
                native = await self.materialized.album(cid.ref)
            else:
                try:
                    native = await self._artist(cid)
                except CommitError:
                    native = None
            if native is not None:
                mapping[text] = native
        committed = call.rewritten(
            lambda k, v: mapping.get(v) if k in keys else None,
            drop=lambda k, v: k in keys and v in wanted and v not in mapping,
        )
        if not any(k in keys for k, _ in committed.params):
            return subsonic_ok(call, {}, self.server())  # nothing in the library to change
        return Forward(committed)

    def would_add(self, method: str, call: RestCall) -> set[str]:
        """The catalog items of a request whose releases it would add to the library: what
        ``_commit`` commits (the queue's current song only; nothing for a star or a rating
        taken back, a rating Navidrome refuses, a refused download, a jukebox command that
        places nothing)."""
        keys = set(COMMITS.get(method, ()))
        wanted = {v for k, v in call.params if k in keys and CatalogId.parse(v)}
        if method == "stream" or not wanted:
            return set()
        if method == "unstar" or (method == "setRating" and not rating(call)):
            return set()
        if method == "jukeboxControl" and call.get("action") not in ("set", "add"):
            return set()
        if method == "download" and any(_kind(v) != "tr" for v in wanted):
            return set()
        if method in _QUEUES:
            current = _current(method, call, call.getall("id"))
            return {current} if current in wanted and _kind(current) == "tr" else set()
        return wanted

    async def counted(self, ref: CatalogRef) -> bool:
        """Whether adding the release counts against the daily cap of the account it is
        added for: not when its songs complete an owned album shown complete with it (owner's
        decision 2026-11-26; the fill adds them for nobody), nor when an owned album has every
        song of it (nothing is added). One or two small queries."""
        if self.owned is None or self._catalog(ref.catalog, None) is None:
            return True
        return await self.owned.owner(str(ref)) is None and await self.owned.exact(str(ref)) is None

    async def completes_own(self, ref: CatalogRef) -> bool:
        """Whether a release that ``counted`` counts would complete an owned album after all
        (``Fills.claims``: the background check may not have saved that album's match yet):
        then it is added for nobody. A catalog request (usually cached) and an owned-album
        lookup - asked only where the account's cap refused a place for it."""
        if self.owned is None or self.catalog is None or self._catalog(ref.catalog, None) is None:
            return False
        try:
            release = await self.catalog.album(ref.id)
        except CatalogError:
            return False
        return await self.owned.claims(release)

    async def new_releases(self, texts: Iterable[str]) -> list[str]:
        """The releases of the catalog items ``texts`` that are not in the library and whose
        addition counts against the daily cap (``counted``): what committing them would add
        (a look: nothing is written), in the items' order. The items are looked up as many
        at a time as ``natives`` commits them."""
        ordered = sorted(set(texts))
        found: dict[int, str] = {}
        limiter = anyio.CapacityLimiter(_PARALLEL)

        async def one(at: int, text: str) -> None:
            cid = CatalogId.parse(text)
            if cid is None or cid.kind == "ar":
                return
            async with limiter:
                try:
                    if cid.kind == "al":
                        album: CatalogRef | None = cid.ref
                    elif await self.materialized.song(cid.ref) is not None:
                        return
                    else:
                        track = await self._fetch(lambda c, i=cid.ref.id: c.song(i), cid)
                        album = track.album or await self._fetch(
                            lambda c, i=cid.ref.id: _album_of(c, i), cid
                        )
                except CommitError:
                    return  # answered with its own error when it is committed
                if (
                    album is not None
                    and await self.materialized.album(album) is None
                    and await self.counted(album)
                ):
                    found[at] = str(album)

        async with anyio.create_task_group() as tg:
            for at, text in enumerate(ordered):
                tg.start_soon(one, at, text)
        return list(dict.fromkeys(found[at] for at in sorted(found)))

    @asynccontextmanager
    async def _places(self, texts: set[str]) -> AsyncIterator[None]:
        """The request's places under its account's daily cap, for every release its
        catalog items would add: taken in one step before the first write, so it adds all
        of them or - refused here (``CommitError``) - none. Those its old IDs took already
        are used; those no write used are given back when the block ends."""
        cap = self.engine.daily_cap
        if cap is None or not cap.on or await cap.limited() is None:
            yield
            return
        new = await self.new_releases(texts)
        async with AsyncExitStack() as taken:
            try:
                await taken.enter_async_context(cap.places(new))
            except MaterializeError:
                # Refused (also when another request took the room since): of the releases,
                # those that complete an owned album of the person's after all take no place
                # - the background check may not have saved its match -, asked only now. A
                # release added as an album of its own is counted at its write.
                counting = [r for r in new if not await self.completes_own(CatalogRef.parse(r))]
                if len(counting) == len(new):
                    raise _limit() from None
                try:
                    await taken.enter_async_context(cap.places(counting))
                except MaterializeError:
                    raise _limit() from None
            yield

    async def natives(
        self,
        texts: set[str],
        trigger: str = "commit",
        *,
        catalogs: Mapping[str, Catalog] | None = None,
    ) -> dict[str, str]:
        """The native IDs of catalog items, materializing their releases if needed.
        ``catalogs``: other catalogs whose items may be added, by key - a playlist import's
        reviewed recordings from the catalogs of add-ons; never a client's request."""
        mapping: dict[str, str] = {}
        failures: list[CommitError] = []
        limiter = anyio.CapacityLimiter(_PARALLEL)

        async def one(text: str) -> None:
            cid = CatalogId.parse(text)
            assert cid is not None
            async with limiter:
                try:
                    mapping[text] = await self.native(cid, trigger, catalogs=catalogs)
                except CommitError as exc:
                    exc.item = text
                    failures.append(exc)

        async with anyio.create_task_group() as tg:
            for text in sorted(texts):
                tg.start_soon(one, text)
        if failures:
            failures[0].also = failures[1:]
            raise failures[0]
        return mapping

    async def native(
        self,
        cid: CatalogId,
        trigger: str = "commit",
        *,
        catalogs: Mapping[str, Catalog] | None = None,
    ) -> str:
        """The native ID for a catalog item, materializing its release if needed: into
        the owned album it is shown with, else as a catalog album. ``catalogs``: as for
        ``natives``."""
        if cid.kind == "tr":
            found = await self.materialized.song(cid.ref)
            if found is not None:
                return found
            track = await self._fetch(lambda c: c.song(cid.ref.id), cid, catalogs)
            album = track.album
            if album is None:
                # The catalog's answer named no album: one that can look for it does now.
                album = await self._fetch(lambda c: _album_of(c, cid.ref.id), cid, catalogs)
            if album is None:
                raise CommitError(NOT_FOUND, "the catalog song has no album")
            await self._album(album, cid, trigger=trigger, catalogs=catalogs)
            found = await self.materialized.song(cid.ref)
            if found is None and self.owned is not None and self._catalog(album.catalog, None):
                # An owned album that has every song of the release: its own song.
                found = await self.owned.exact_song(str(album), cid.ref)
            if found is None:  # e.g. a bonus track a fill left out: add just this one
                await self._album(album, cid, only=cid.ref, trigger=trigger, catalogs=catalogs)
                found = await self.materialized.song(cid.ref)
            if found is None:
                raise CommitError(NOT_FOUND, "the song is not on its album's release")
            return found
        if cid.kind == "al":
            found = await self.materialized.album(cid.ref)
            if found is not None:
                return found
            return await self._album(cid.ref, cid, trigger=trigger, catalogs=catalogs)
        return await self._artist(cid)

    def _catalog(self, key: str, catalogs: Mapping[str, Catalog] | None) -> Catalog | None:
        """The catalog of the items with the key ``key``: the installation's, else one of
        ``catalogs``."""
        if self.catalog is not None and self.catalog.key == key:
            return self.catalog
        return (catalogs or {}).get(key)

    async def _fetch(
        self, get: Any, cid: CatalogId, catalogs: Mapping[str, Catalog] | None = None
    ) -> Any:
        catalog = self._catalog(cid.ref.catalog, catalogs)
        if catalog is None:
            raise CommitError(NOT_FOUND, "catalog item not found")
        try:
            return await get(catalog)
        except CatalogError as exc:
            if exc.kind == "not_found":
                raise CommitError(NOT_FOUND, "catalog item not found") from None
            raise CommitError(0, "catalog unavailable") from None

    async def _album(
        self,
        ref: CatalogRef,
        cid: CatalogId,
        *,
        only: CatalogRef | None = None,
        trigger: str = "commit",
        catalogs: Mapping[str, Catalog] | None = None,
    ) -> str:
        async with self._locks.hold(str(ref)):
            found = await self.materialized.album(ref)
            if found is not None and only is None:
                return found
            if (
                found is None
                and (cap := self.engine.daily_cap) is not None
                and cap.on
                and await self.counted(ref)
            ):
                # New to the library: the account's daily cap is looked at before the
                # catalog is asked for the release and its cover (the write asks again) -
                # unless the release would complete the person's own album after all.
                try:
                    await cap.check([str(ref)])
                except MaterializeError:
                    if not await self.completes_own(ref):
                        raise _limit() from None
            started = time.monotonic()
            release = None
            # Owned albums are matched and filled from the installation's catalog: a
            # release of another catalog (an add-on's, for an import) is a catalog album.
            owned = self.owned if self._catalog(ref.catalog, None) is not None else None
            if found is None and owned is not None:
                try:
                    release = await owned.saved_release(str(ref))
                except NavidromeError:
                    raise CommitError(
                        0, "could not inspect the owned album", category="owned_fill"
                    ) from None
            if release is None:
                release = await self._fetch(lambda c: c.album(ref.id), cid, catalogs)
            # A song's commit: its album must list it - checked before anything is written
            # (the album's answer may differ from the one that named it as the song's).
            wanted = only if only is not None else cid.ref if cid.kind == "tr" else None
            if wanted is not None and wanted not in {t.ref for t in release.tracks}:
                raise CommitError(NOT_FOUND, "the song is not on its album's release")
            if found is None and owned is not None:
                try:
                    claimed = await owned.first_use(release, trigger)
                except ChoiceRefused as exc:
                    message = (
                        "could not add the catalog album: it would join an owned album"
                        if exc.category == "album_collision"
                        else "could not add the album's missing songs"
                    )
                    raise CommitError(0, message, category=exc.category) from None
                except MaterializeError as exc:
                    if reached(exc):
                        raise _limit() from None
                    category = (
                        "selection_changed"
                        if exc.reason == "the release differs from the saved selection"
                        else "owned_fill"
                    )
                    raise CommitError(
                        0, "could not add the album's missing songs", category=category
                    ) from None
                except NavidromeError:
                    raise CommitError(
                        0, "could not add the album's missing songs", category="owned_fill"
                    ) from None
                if claimed is not None:
                    found = await self.materialized.album(ref)
                    if found is None and await owned.exact(str(ref)) == claimed:
                        return claimed  # it has every song of the release: nothing added
                    if found is None:
                        raise CommitError(
                            0, "could not add the album's missing songs", category="owned_fill"
                        )
                    return found
            cover = await self._cover(release, catalogs) if found is None else None
            try:
                result = await self.engine.materialize(
                    release, cover=cover, only=[only] if only is not None else None
                )
            except MaterializeError as exc:
                if reached(exc):
                    raise _limit() from None
                log.warning("commit of %s failed: %s", ref, exc.reason)
                category = (
                    "album_collision"
                    if exc.reason == "the placeholders joined another album"
                    else "library_preparation"
                )
                raise CommitError(
                    0, f"could not add the catalog album: {exc.reason}", category=category
                ) from None
            self.materializations += 1
            if self.committed is not None:
                self.committed()
            log.info(
                "committed %s: %d placeholder(s) in %.1fs",
                ref,
                len(result.created),
                time.monotonic() - started,
            )
            return result.album_id

    async def cover_for(self, release: CatalogRelease) -> bytes | None:
        """The catalog's cover for a catalog album added back (best effort)."""
        return await self._cover(release)

    async def _cover(
        self, release: CatalogRelease, catalogs: Mapping[str, Catalog] | None = None
    ) -> bytes | None:
        """The catalog's cover for a catalog-only album (best effort): from the catalog
        of the release (``catalogs``: as for ``natives``)."""
        url = artwork_url(release.artwork_template, self.artwork_size)
        catalog = self._catalog(release.ref.catalog, catalogs)
        if url is None or catalog is None:
            return None
        try:
            data, _ = await catalog.artwork(url)
        except CatalogError as exc:
            log.info("no cover for %s: %s", release.ref, exc.reason)
            return None
        # (A JPEG by its bytes, whatever the catalog calls it: it is written as cover.jpg.)
        return data if raster_type(data) == "image/jpeg" else None

    async def _artist(self, cid: CatalogId) -> str:
        artist = await self._fetch(lambda c: c.artist(cid.ref.id), cid)
        try:
            found = await self.navidrome.subsonic(
                "search3",
                [
                    ("query", artist.name),
                    ("musicFolderId", str(self.navidrome.library_id)),
                    ("artistCount", "20"),
                    ("albumCount", "0"),
                    ("songCount", "0"),
                ],
            )
        except NavidromeError as exc:
            raise CommitError(0, f"library search failed: {exc}") from None
        wanted = fold(artist.name)
        for entry in found.get("searchResult3", {}).get("artist", []):
            if fold(entry.get("name")) == wanted:
                return str(entry["id"])
        raise CommitError(NOT_FOUND, "this artist has no albums in the library yet")


def _limit() -> CommitError:
    """The account's daily cap on adding is reached: nothing was written."""
    return CommitError(0, MESSAGE, category=CATEGORY)


async def _album_of(catalog: Any, song_id: str) -> CatalogRef | None:
    """The album of a song whose answer named none, from a catalog that can look for it
    (``catalog.base``: an optional ``album_of``); None from any other."""
    lookup = getattr(catalog, "album_of", None)
    if lookup is None:
        return None
    found: CatalogRef | None = await lookup(song_id)
    return found


def _kind(text: str) -> str | None:
    cid = CatalogId.parse(text)
    return cid.kind if cid else None


def _index(call: RestCall) -> int | None:
    try:
        position = int(call.get("currentIndex") or "")
    except ValueError:
        return None
    return position if position >= 0 else None


def _current(method: str, call: RestCall, ids: list[str]) -> str | None:
    """The queue's current song as the client sent it."""
    if method == "savePlayQueue":
        return call.get("current")
    position = _index(call)
    return ids[position] if position is not None and position < len(ids) else None

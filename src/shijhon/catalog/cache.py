"""TTL cache and request coalescing in front of any catalog.

Concurrent identical requests share one call to the catalog, and answers are reused for
a while, so clients that prefetch every album they list, and search-as-you-type, do not
become per-request catalog traffic. Failures are not cached.

A song shown moments ago - in a search result or an album - is remembered as the catalog
answered it: while the catalog fails (an outage, a service it needs down) or keeps a song
lookup waiting more than a moment, a song looked up by its ID (a play of it) is that song,
so a play does not depend on a second catalog request succeeding (without this, a
catalog failure answers every request of a play with an error). Only for failures:
"not found" stays not found.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from typing import Any

import anyio
from async_lru import alru_cache

from shijhon.catalog import base
from shijhon.catalog.artwork import ArtworkIndex, raster_type
from shijhon.catalog.base import (
    Catalog,
    CatalogError,
    Kinds,
    PartialReleases,
    SearchResults,
    addresses_for_clients,
    client_artwork_template,
    only,
)
from shijhon.catalog.model import (
    CatalogArtist,
    CatalogRef,
    CatalogRelease,
    CatalogTrack,
    parse_item_artist,
)
from shijhon.delivery import pacing

log = logging.getLogger(__name__)
SHOWN_SONGS = 5000  # songs of recent answers remembered for a catalog failure
SHOWN_WAIT = 2.0  # seconds a remembered song's lookup may take before it is used instead


# A cached call shared by its callers at the most urgent one's urgency (``pacing.shared``):
# a listener asking for what a radio's lookup is fetching never waits at the radio's rank.
_one = pacing.shared


def _noting[T](
    call: Callable[..., Awaitable[T]], note: Callable[[T], None]
) -> Callable[..., Coroutine[Any, Any, T]]:
    """``call``, with the artwork of what it answers noted on every answer (cached or not)."""

    async def noted(*args: Any, **kwargs: Any) -> T:
        answer = await call(*args, **kwargs)
        note(answer)
        return answer

    if hasattr(call, "cache_clear"):
        noted.cache_clear = call.cache_clear  # type: ignore[attr-defined]
    if hasattr(call, "cache_invalidate"):
        noted.cache_invalidate = call.cache_invalidate  # type: ignore[attr-defined]
    return noted


def _with_cache[T](
    call: Callable[..., Coroutine[Any, Any, T]], cached: Callable[[], Any]
) -> Callable[..., Coroutine[Any, Any, T]]:
    """``call``, cleared and invalidated as the cached call ``cached()`` names."""

    async def calling(*args: Any, **kwargs: Any) -> T:
        return await call(*args, **kwargs)

    calling.cache_clear = lambda: cached().cache_clear()  # type: ignore[attr-defined]
    calling.cache_invalidate = lambda *a: cached().cache_invalidate(*a)  # type: ignore[attr-defined]
    return calling


class CachedCatalog:
    """``index``: the artwork of every answer is noted there."""

    def __init__(
        self,
        inner: Catalog,
        *,
        ttl: float,
        maxsize: int = 4096,
        index: ArtworkIndex | None = None,
        remember: int = SHOWN_SONGS,
    ) -> None:
        self.inner = inner
        self.key = inner.key
        self.region = inner.region
        self.index = index or ArtworkIndex()
        index = self.index
        # Songs of recent answers, by catalog ID: a song while the catalog fails (0: none,
        # for a cache no play asks).
        self._shown: OrderedDict[str, CatalogTrack] = OrderedDict()
        self._remember = remember
        self._told: dict[str, float] = {}  # the fallback's log line: once a minute a song

        def searched(results: Any) -> None:
            index.results(results)
            self._keep(results.songs)

        def listed(tracks: tuple[CatalogTrack, ...]) -> None:
            index.tracks(tracks)
            self._keep(tracks)

        def released(release: CatalogRelease) -> None:
            index.releases([release])
            self._keep(release.tracks)

        # (A search for some kinds of items only is kept apart from a whole one.)
        self._search = _noting(_one(alru_cache(maxsize=maxsize, ttl=ttl)(inner.search)), searched)
        self.album = _noting(_one(alru_cache(maxsize=maxsize, ttl=ttl)(inner.album)), released)
        self._song = _noting(
            _one(alru_cache(maxsize=maxsize, ttl=ttl)(inner.song)), lambda t: index.tracks([t])
        )
        self.songs_by_isrc = _one(alru_cache(maxsize=maxsize, ttl=ttl)(inner.songs_by_isrc))
        self.artist = _noting(
            _one(alru_cache(maxsize=maxsize, ttl=ttl)(self._artist)), lambda a: index.artists([a])
        )
        self.artist_releases = _noting(
            _one(alru_cache(maxsize=maxsize, ttl=ttl)(self._artist_releases)), index.releases
        )
        self.top_songs = _noting(
            _one(alru_cache(maxsize=maxsize, ttl=ttl)(self._top_songs)), listed
        )
        self.similar_artists = _noting(
            _one(alru_cache(maxsize=maxsize, ttl=ttl)(self._similar_artists)), index.artists
        )
        self.similar_songs = _noting(
            _one(alru_cache(maxsize=maxsize, ttl=ttl)(self._similar_songs)), listed
        )
        # Failures are not cached: a later search asks again.
        self.artists_of = _one(alru_cache(maxsize=maxsize, ttl=ttl)(self._artists_of))
        # Images are larger: fewer are kept (clients' covers are kept on disk).
        self.artwork = _one(alru_cache(maxsize=64, ttl=ttl)(self._artwork))
        guard = getattr(inner, "validate_identity", None)
        if guard is not None:
            for name in (
                "_search",
                "album",
                "_song",
                "songs_by_isrc",
                "artist",
                "artist_releases",
                "top_songs",
                "similar_artists",
                "similar_songs",
                "artists_of",
                "artwork",
            ):
                setattr(self, name, self._guarded(getattr(self, name), guard))
        self.search = _with_cache(self._kinds_search, lambda: self._search)

    @staticmethod
    def _guarded(call: Any, guard: Any) -> Any:
        async def checked(*args: Any, **kwargs: Any) -> Any:
            await guard()
            answer = await call(*args, **kwargs)
            await guard()
            return answer

        for name in ("cache_clear", "cache_invalidate"):
            if hasattr(call, name):
                setattr(checked, name, getattr(call, name))
        return checked

    @property
    def client_artwork(self) -> bool:
        return addresses_for_clients(self.inner)

    @property
    def searches_kinds(self) -> bool:
        """Whether a search for some kinds of items asks the catalog for those alone."""
        return bool(getattr(self.inner, "searches_kinds", False))

    async def _kinds_search(
        self, term: str, limit: int = 20, kinds: Kinds | None = None
    ) -> SearchResults:
        """The catalog's answer, kept for a while; ``kinds``: only those lists (asked for
        alone of a catalog that can be, ``base.search``)."""
        if kinds is not None and self.searches_kinds:
            found: SearchResults = await self._search(term, limit, kinds=kinds)
            return found
        return only(await self._search(term, limit), kinds)

    async def client_artwork_template(self, template: str | None) -> str | None:
        return await client_artwork_template(self.inner, template)

    async def validate_identity(self) -> None:
        """Apply the same guard before a view serves a saved catalog list."""
        guard = getattr(self.inner, "validate_identity", None)
        if guard is not None:
            await guard()

    async def requests_at_once(self) -> int | None:
        """The wrapped catalog's own limit on requests at once, when it declares one."""
        declared = getattr(self.inner, "requests_at_once", None)
        return await declared() if declared is not None else None

    async def fresh_album(self, ident: str) -> CatalogRelease:
        """The album as the catalog answers it now, past the cache, which then keeps
        this answer: a check before adding the album and the addition read the same."""
        self.album.cache_invalidate(ident)  # type: ignore[attr-defined]
        return await self.album(ident)

    async def aclose(self) -> None:
        await self.inner.aclose()

    async def _artwork(self, url: str) -> tuple[bytes, str]:
        """The catalog's image, when it is one Shijhon serves (``raster_type``): anything
        else is a failure, so it is never kept here - the next request asks again."""
        data, content_type = await self.inner.artwork(url)
        if raster_type(data) is None:
            raise CatalogError("invalid", "artwork that is not a JPEG, PNG, GIF or WebP image")
        return data, content_type

    async def song(self, song_id: str) -> CatalogTrack:
        """The catalog's song; while the catalog fails, or keeps the lookup waiting
        more than a moment, the song as a recent answer showed it (a search result, an
        album). A lookup given up on goes on for the next request (shared, cached)."""
        guard = getattr(self.inner, "validate_identity", None)
        if guard is not None:
            await guard()
        shown = self._shown.get(song_id)
        if shown is None:
            return await self._song(song_id)
        try:
            with anyio.move_on_after(SHOWN_WAIT):
                return await self._song(song_id)
            why = f"no answer within {SHOWN_WAIT:g}s"
        except CatalogError as exc:
            if exc.kind == "not_found":
                raise
            why = exc.reason
        if guard is not None:
            await guard()  # a changed identity during the lookup cannot use the fallback
        now = time.monotonic()
        if now - self._told.get(song_id, -60.0) >= 60.0:
            self._told[song_id] = now
            if len(self._told) > 1000:
                self._told = {k: v for k, v in self._told.items() if now - v < 60.0}
            log.info("catalog unavailable (%s): %r as a recent answer showed it", why, shown.title)
        return shown

    def remember(self, songs: Iterable[CatalogTrack]) -> None:
        """Songs an answer showed from elsewhere (a saved list): their artwork, and the
        songs themselves for a catalog failure, as if the catalog had just answered."""
        songs = tuple(songs)
        self.index.tracks(songs)
        self._keep(songs)
        # A catalog that cannot be asked for one song (it knows the songs its answers
        # showed) is told these too: a saved list's songs play after a restart.
        told = getattr(self.inner, "remember", None)
        if told is not None:
            told(songs)

    def _keep(self, songs: Iterable[CatalogTrack]) -> None:
        if self._remember <= 0:
            return
        for track in songs:
            self._shown[track.ref.id] = track
            self._shown.move_to_end(track.ref.id)
        while len(self._shown) > self._remember:
            self._shown.popitem(last=False)

    async def album_of(self, song_id: str) -> CatalogRef | None:
        """The album of a song whose catalog answer named none, from a catalog that can
        look for it (an optional ``album_of``; it may cost requests, so only a commit
        asks); None otherwise."""
        lookup = getattr(self.inner, "album_of", None)
        if lookup is None:
            return None
        # (Albums are opened through this cache: the answer the lookup checked is the one
        # the commit then writes.)
        found: CatalogRef | None = await lookup(song_id, self.album)
        return found

    async def _real_artist(self, artist_id: str) -> str:
        """The catalog's own ID for an artist referenced through the song or album that
        credits it (``item_artist``): that item's artist items, one request (cached)."""
        found = parse_item_artist(artist_id)
        if found is None:
            return artist_id
        kind, item_id, index = found
        # The catalog's own answer (a remembered song has no artist items).
        item = await (self._song(item_id) if kind == "t" else self.album(item_id))
        refs = item.artist_refs
        if not refs:
            label = "songs" if kind == "t" else "albums"
            lookup = await self._artists_of(
                (item_id,) if kind == "t" else (), (item_id,) if kind == "a" else ()
            )
            refs = lookup.get(f"{label}:{item_id}", ())
        if index < len(refs):
            return refs[index].id
        if len(refs) == 1:  # the credit named more artists than the catalog lists
            return refs[0].id
        raise CatalogError("not_found", "no such artist on that item")

    async def _artists_of(
        self, songs: tuple[str, ...], albums: tuple[str, ...]
    ) -> dict[str, tuple[CatalogRef, ...]]:
        lookup = getattr(self.inner, "artists_of", None)
        return await lookup(songs, albums) if lookup is not None else {}

    async def discovery_kinds(self) -> Kinds:
        return await base.discovery_kinds(self.inner)

    async def _similar_artists(self, artist_id: str, limit: int) -> tuple[CatalogArtist, ...]:
        return await base.similar_artists(self.inner, await self._real_artist(artist_id), limit)

    async def _similar_songs(self, song_id: str, limit: int) -> tuple[CatalogTrack, ...]:
        return await base.similar_songs(self.inner, song_id, limit)

    async def _top_songs(self, artist_id: str, limit: int = 10) -> tuple[CatalogTrack, ...]:
        lookup = getattr(self.inner, "top_songs", None)
        if lookup is None:
            return ()
        found: tuple[CatalogTrack, ...] = await lookup(await self._real_artist(artist_id), limit)
        return found

    async def _artist(self, artist_id: str) -> CatalogArtist:
        return await self.inner.artist(await self._real_artist(artist_id))

    async def _artist_releases(self, artist_id: str) -> tuple[CatalogRelease, ...]:
        real = await self._real_artist(artist_id)
        answer = await self.inner.artist_releases(real)
        if isinstance(answer, PartialReleases):
            asyncio.get_running_loop().call_later(
                answer.retry_after,
                self.artist_releases.cache_invalidate,  # type: ignore[attr-defined]
                artist_id,
            )
        return answer

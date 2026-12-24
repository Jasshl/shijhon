"""The typed catalog interface that every catalog adapter implements.

Adapters only fetch and translate; caching, request coalescing and edition
de-duplication are shared (``cache.py``, ``editions.py``). Shijhon ships no adapter for a
third-party catalog, no catalog credentials and no token service: adapters are
separate packages (``plugin.py``), and users configure a catalog themselves.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from shijhon.catalog.model import (
    CatalogArtist,
    CatalogRef,
    CatalogRelease,
    CatalogTrack,
)


class CatalogError(Exception):
    """kind: not_found | unauthorized | rate_limited | unavailable | invalid. ``busy``: an
    "unavailable" that only said it is busy now (an add-on's "not ready yet" that names a
    short time or says it is busy, still busy when the request's time ran out): no outage,
    so no reason to rest. ``transient``: an "unavailable" of this one request - no answer
    within the catalog's time, or the add-on's own error (an HTTP 5xx, a lost connection) -
    that the next request may not get: an outage only when nothing else answers either.
    ``retry_after``: the seconds the catalog said to wait (a rate limit's, or a "not ready
    yet" longer than busy; None: none named)."""

    def __init__(
        self,
        kind: str,
        reason: str,
        *,
        busy: bool = False,
        transient: bool = False,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(f"{kind}: {reason}")
        self.kind = kind
        self.reason = reason
        self.busy = busy
        self.transient = transient
        self.retry_after = retry_after


class UnrecognizedArtwork(CatalogError):
    """The current catalog did not name this address; a cached template needs refreshing."""

    def __init__(self) -> None:
        super().__init__("invalid", "not an artwork address of this catalog")


@dataclass(frozen=True)
class SearchResults:
    artists: tuple[CatalogArtist, ...] = ()
    albums: tuple[CatalogRelease, ...] = ()  # without tracks
    songs: tuple[CatalogTrack, ...] = ()


# What a search may be asked for (``search``'s ``kinds``): its songs, albums, artists.
Kinds = frozenset[str]
TRACKS: Kinds = frozenset({"track"})
ALBUMS: Kinds = frozenset({"album"})
ARTISTS: Kinds = frozenset({"artist"})
ALBUMS_AND_ARTISTS: Kinds = ALBUMS | ARTISTS


def only(results: SearchResults, kinds: Kinds | None) -> SearchResults:
    """``results`` with only the lists of ``kinds`` (None: all of them)."""
    if kinds is None:
        return results
    return SearchResults(
        results.artists if "artist" in kinds else (),
        results.albums if "album" in kinds else (),
        results.songs if "track" in kinds else (),
    )


async def search(catalog: Catalog, term: str, limit: int, kinds: Kinds) -> SearchResults:
    """A search of ``catalog`` for only some kinds of items: asked for those alone of a
    catalog that can be (``searches_kinds``: an add-on's, whose searches then cost fewer
    requests), else its whole answer with only those lists kept."""
    if getattr(catalog, "searches_kinds", False):
        found: SearchResults = await catalog.search(term, limit, kinds=kinds)  # type: ignore[call-arg]
        return only(found, kinds)
    return only(await catalog.search(term, limit), kinds)


class PartialReleases(tuple[CatalogRelease, ...]):
    """Releases read before a paging failure: retry soon, never save as a complete list."""

    retry_after = 60.0


async def discovery_kinds(catalog: Catalog) -> Kinds:
    """Optional related-item lists. Check before searching for a seed's catalog ID."""
    declared = getattr(catalog, "discovery_kinds", None)
    if declared is not None:
        return frozenset(await declared()) & (ARTISTS | TRACKS)
    kinds = ARTISTS if callable(getattr(catalog, "similar_artists", None)) else frozenset()
    return kinds | TRACKS if callable(getattr(catalog, "similar_songs", None)) else kinds


async def similar_artists(catalog: Catalog, ident: str, limit: int) -> tuple[CatalogArtist, ...]:
    """The optional similar_artists(artist_id, limit) in provider order, best first."""
    lookup = getattr(catalog, "similar_artists", None)
    if limit <= 0 or lookup is None:
        return ()
    rows = await lookup(ident, limit)
    return tuple(
        row
        for row in rows[:limit]
        if isinstance(row, CatalogArtist) and row.ref.catalog == catalog.key and row.ref.id != ident
    )


async def similar_songs(catalog: Catalog, ident: str, limit: int) -> tuple[CatalogTrack, ...]:
    """The optional similar_songs(song_id, limit) in provider order, best first."""
    lookup = getattr(catalog, "similar_songs", None)
    if limit <= 0 or lookup is None:
        return ()
    rows = await lookup(ident, limit)
    return tuple(
        row
        for row in rows[:limit]
        if isinstance(row, CatalogTrack) and row.ref.catalog == catalog.key and row.ref.id != ident
    )


class Catalog(Protocol):
    """One catalog, in one of its regions when it has several. IDs are the catalog's
    own: letters, digits and dots (``model.ITEM_ID``).

    ``key`` is the catalog part of every reference and ID Shijhon keeps (``CatalogRef``,
    ``sh.al.<key>.<id>``): lower-case letters and digits, starting with a letter, and never
    changed once a library holds its items. ``region`` is the market the answers are for
    (what is available differs between them), "" for a catalog without regions; matches
    and saved lists are kept per key and region (``scope``).

    Every failure is a ``CatalogError`` with its kind and a short reason - never an
    address, a token or another secret (reasons are logged and shown). A catalog may also
    have ``async def check(self) -> None``: one small request past any cache, for the
    dashboard's "Check now" (without it, a search is made); and, when its songs do not all
    name their album (``CatalogTrack.album`` None), ``async def album_of(self, song_id,
    album) -> CatalogRef | None``: the album of such a song, asked for when the song is
    added to the library (it may cost requests, within a time of its own; ``album``: how to
    open an album meanwhile - the cache's ``album``, so that the answer it checks is the
    one then written; None: not found - the song cannot be added).
    """

    key: str
    region: str

    async def search(self, term: str, limit: int = 20) -> SearchResults:
        """Artists, albums (without tracks) and songs for ``term``, at most ``limit`` of
        each, in the catalog's own order."""
        ...

    async def album(self, album_id: str) -> CatalogRelease:
        """The release with all its tracks (ISRC, disc and track numbers, durations)."""
        ...

    async def song(self, song_id: str) -> CatalogTrack:
        """One track, with its album reference."""
        ...

    async def songs_by_isrc(self, isrc: str) -> tuple[CatalogTrack, ...]:
        """The tracks with this ISRC (on any release), with their album references; none
        for an ISRC nobody has, and from a catalog that cannot look songs up by ISRC
        (owned albums are then matched by their titles alone)."""
        ...

    async def artist(self, artist_id: str) -> CatalogArtist: ...

    async def artist_releases(self, artist_id: str) -> tuple[CatalogRelease, ...]:
        """The artist's albums, singles and EPs (without tracks), as the catalog lists
        them; edition de-duplication happens elsewhere."""
        ...

    async def top_songs(self, artist_id: str, limit: int = 10) -> tuple[CatalogTrack, ...]:
        """The artist's most popular songs, as the catalog ranks them, with their album
        references (at most ``limit``, fewer when the catalog offers fewer; none for an
        artist without any, and from a catalog without such a ranking)."""
        ...

    async def artists_of(
        self, songs: tuple[str, ...], albums: tuple[str, ...]
    ) -> dict[str, tuple[CatalogRef, ...]]:
        """The artist items of these songs and albums, keyed "songs:<id>" and
        "albums:<id>"; items without any are left out. Asked for what a search showed
        without artist items (``artist_refs`` empty); a catalog whose search answers
        name them is never asked, and may answer with nothing."""
        ...

    async def artwork(self, url: str) -> tuple[bytes, str]:
        """Image bytes and content type of a catalog artwork URL: an artwork template of
        one of its items with the size filled in (``model.artwork_url``). An address that
        is not the catalog's own image address is refused ("invalid"), never fetched.
        A raster image - JPEG, PNG, GIF or WebP: Shijhon reads the type from the bytes and
        serves nothing else (``artwork.raster_type``); a cover written into the library is a
        JPEG."""
        ...

    async def aclose(self) -> None: ...


def addresses_for_clients(catalog: Catalog) -> bool:
    """Whether clients may be given the catalog's artwork addresses as they are
    (``artistImageUrl``, the image fields of the album and artist info answers). A
    catalog that says ``client_artwork = False`` (optional; True without it) names
    addresses that only Shijhon's own artwork path may fetch (``Catalog.artwork``: its
    checks, its limits): its images reach clients by their cover art IDs alone. Use
    ``client_artwork_template`` for a particular address: it also applies any per-address
    policy the catalog provides."""
    return bool(getattr(catalog, "client_artwork", True))


def scope(catalog: Catalog) -> str:
    """What saved matches, plans and lists belong to: the catalog and its region
    ("<key>.<region>"; the key alone for a catalog without regions)."""
    return f"{catalog.key}.{catalog.region}" if catalog.region else catalog.key


async def client_artwork_template(catalog: Catalog, template: str | None) -> str | None:
    """An optional per-address policy, checked when an image address is given to apps."""
    policy = getattr(catalog, "client_artwork_template", None)
    if policy is not None:
        result: str | None = await policy(template)
        return result
    return template if addresses_for_clients(catalog) else None

"""Optional artist and recording recommendations for discovery mixes.

Only the background worker asks providers. A recommendation is a name to check
against the library and catalog, never authority to add or play a recording.
"""

from __future__ import annotations

import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from importlib.metadata import entry_points
from itertools import zip_longest
from typing import TYPE_CHECKING, Any

import anyio
import httpx

from shijhon.catalog import base
from shijhon.catalog.model import CatalogTrack
from shijhon.catalog.plugin import Context
from shijhon.matching.normalize import fold, lead_credit
from shijhon.playlists.model import Connection, is_text, music_key
from shijhon.playlists.resolve import choose, searched
from shijhon.playlists.similar import Similarity
from shijhon.taste.tuning import DAY, SONGS_PER_NEIGHBOR
from shijhon.views.ids import CatalogId

if TYPE_CHECKING:
    from shijhon.playlists.service import Playlists

log = logging.getLogger(__name__)
SEED_LIMIT = 12
RELATED_LIMIT = 20
TOP_LIMIT = 40


@dataclass(frozen=True)
class Adapter:
    """A trusted package's shijhon.discovery entry point. Best matches first."""

    similar_artists: Callable[[httpx.AsyncClient, str, int], Awaitable[Sequence[str]]] | None = None
    similar_songs: (
        Callable[[httpx.AsyncClient, str, str, int], Awaitable[Sequence[tuple[str, str]]]] | None
    ) = None


def _load(name: str) -> Adapter:
    entries = entry_points(group="shijhon.discovery", name=name)
    if len(entries) != 1:
        raise ValueError("missing or duplicate discovery adapter")
    adapter = next(iter(entries)).load()
    if not isinstance(adapter, Adapter) or not (adapter.similar_artists or adapter.similar_songs):
        raise ValueError("invalid discovery adapter")
    return adapter


@dataclass(frozen=True)
class Seed:
    key: str
    name: str
    ident: str
    song: dict[str, Any] | None


@dataclass(frozen=True)
class Neighbor:
    name: str
    ident: str = ""  # Only the active catalog can supply this ID.


@dataclass(frozen=True)
class Song:
    artist: str
    title: str
    album: str = ""
    isrc: str = ""
    duration: int = 0


@dataclass
class Batch:
    artists: dict[tuple[str, str], list[Neighbor]] = field(default_factory=dict)
    songs: dict[tuple[str, str], list[Song]] = field(default_factory=dict)
    top: dict[str, list[Song]] = field(default_factory=dict)
    catalog_paused: bool = False


class RelatedCache:
    """The last answers per owner for local previews. Never persist library IDs."""

    def __init__(self) -> None:
        self.saved: OrderedDict[str, tuple[float, object, Batch]] = OrderedDict()

    def read(self, owner: str, context: object) -> Batch:
        if prior := self.saved.get(owner):
            until, used, batch = prior
            if time.monotonic() < until and context == used:
                return batch
        return Batch()

    def keep(self, owner: str, context: object, batch: Batch) -> None:
        self.saved[owner] = time.monotonic() + DAY, context, batch
        self.saved.move_to_end(owner)
        if len(self.saved) > 64:
            self.saved.popitem(last=False)


def _valid(value: str) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 300 and is_text(value) and bool(fold(value))


def _neighbors(seed: Seed, rows: Sequence[Neighbor]) -> list[Neighbor]:
    distinct: dict[str, Neighbor] = {}
    for artist in rows[:RELATED_LIMIT]:
        if _valid(artist.name) and (name := fold(lead_credit(artist.name))) != seed.key:
            distinct.setdefault(name, artist)
    return list(distinct.values())


def _songs(rows: Sequence[Song], seed: Seed | None = None) -> list[Song]:
    distinct: dict[str, Song] = {}
    own = music_key(seed.song["artist"], seed.song["title"]) if seed and seed.song else ""
    for song in rows[:RELATED_LIMIT]:
        if _valid(song.artist) and _valid(song.title):
            key = music_key(song.artist, song.title)
            if key != own:
                distinct.setdefault(key, song)
    return list(distinct.values())


def _song(track: CatalogTrack) -> Song:
    return Song(track.artist, track.title, track.album_title or "", track.isrc or "", track.seconds)


async def _artist(catalog: base.Catalog, name: str) -> str:
    found = await base.search(catalog, name, 10, base.ARTISTS)
    ids = {
        a.ref.id
        for a in found.artists
        if a.ref.catalog == catalog.key and fold(a.name) == fold(name)
    }
    return ids.pop() if len(ids) == 1 else ""


async def _recording(catalog: base.Catalog, song: dict[str, Any]) -> str:
    found = await base.search(catalog, f"{song['artist']} {song['title']}", 20, base.TRACKS)
    match = choose(song, searched(found.songs, by_release=True))
    cid = CatalogId.parse(match.id) if match else None
    return cid.ref.id if cid and cid.ref.catalog == catalog.key else ""


async def _catalog(catalog: base.Catalog, seeds: list[Seed], batch: Batch) -> None:
    kinds = await base.discovery_kinds(catalog)
    for seed in seeds:
        try:
            if "artist" in kinds:
                cid = CatalogId.parse(seed.ident)
                ident = (
                    cid.ref.id
                    if cid and cid.kind == "ar" and cid.ref.catalog == catalog.key
                    else await _artist(catalog, seed.name)
                )
                if ident:
                    artists = await base.similar_artists(catalog, ident, RELATED_LIMIT)
                    batch.artists["catalog", seed.key] = _neighbors(
                        seed, [Neighbor(a.name, a.ref.id) for a in artists]
                    )
            if "track" in kinds and seed.song and (ident := await _recording(catalog, seed.song)):
                tracks = await base.similar_songs(catalog, ident, RELATED_LIMIT)
                batch.songs["catalog", seed.key] = _songs([_song(t) for t in tracks], seed)
        except base.CatalogError as exc:
            if exc.kind == "not_found":
                continue
            batch.catalog_paused = exc.kind in ("rate_limited", "unauthorized")
            raise


async def _external(name: str, seeds: list[Seed], batch: Batch) -> None:
    adapter = await anyio.to_thread.run_sync(_load, name, abandon_on_cancel=True)
    provider = "adapter." + name
    async with Context(timeout_seconds=5).http() as http:
        for seed in seeds:
            if adapter.similar_artists:
                names = await adapter.similar_artists(http, seed.name, RELATED_LIMIT)
                batch.artists[provider, seed.key] = _neighbors(
                    seed, [Neighbor(n) for n in names[:RELATED_LIMIT]]
                )
            if adapter.similar_songs and seed.song:
                pairs = await adapter.similar_songs(
                    http, seed.song["artist"], seed.song["title"], RELATED_LIMIT
                )
                batch.songs[provider, seed.key] = _songs(
                    [Song(a, t) for a, t in pairs[:RELATED_LIMIT]], seed
                )


async def _optional(provider: str, ask: Callable[[], Awaitable[None]]) -> None:
    try:
        await ask()
    except Exception as exc:
        # Adapter exceptions can include request URLs, credentials or seed names.
        log.warning("discovery: %s recommendations unavailable (%s)", provider, type(exc).__name__)


async def _top(catalog: base.Catalog, batch: Batch, skip: set[str], limit: int) -> None:
    """Give each seed and provider a turn. Prefer an ID supplied by this catalog."""
    ids = {fold(a.name): a.ident for artists in batch.artists.values() for a in artists if a.ident}
    wanted: dict[str, str] = {}
    for row in zip_longest(*batch.artists.values()):
        for artist in row:
            if artist and fold(lead_credit(artist.name)) not in skip:
                wanted.setdefault(fold(artist.name), artist.name)
    for key, name in list(wanted.items())[:limit]:
        try:
            ident = ids.get(key) or await _artist(catalog, name)
            if not ident:
                continue
            tracks = await catalog.top_songs(ident, SONGS_PER_NEIGHBOR)
            if not tracks:
                # Catalogs without popularity data can still list an artist's songs.
                tracks = (await base.search(catalog, name, 10, base.TRACKS)).songs
        except base.CatalogError as exc:
            if exc.kind == "not_found":
                continue
            raise
        batch.top[key] = _songs(
            [
                _song(t)
                for t in tracks[:10]
                if t.ref.catalog == catalog.key
                and (not t.artist_refs or t.artist_refs[0].id == ident)
                and fold(lead_credit(t.artist)) == fold(lead_credit(name))
            ][:SONGS_PER_NEIGHBOR]
        )


async def related(
    service: Playlists,
    connection: Connection,
    seeds: list[Seed],
    skip: set[str],
    depth: int,
    *,
    local: bool,
) -> Batch:
    if not seeds:
        return Batch()
    owner = connection.user_id
    catalog = service.catalog
    lastfm = service.history.lastfm_key(connection)
    external = connection.similar_source != "navidrome"
    adapters = service.settings.discovery_adapters if external else []
    context = (
        catalog,
        connection.similar_source,
        bool(lastfm),
        tuple(adapters),
        [(s.key, s.ident, s.name, s.song["title"] if s.song else "") for s in seeds],
    )
    if local:
        return service.related.read(owner, context)

    async def library() -> None:
        own = service.history.own()
        for seed in seeds:
            ident = seed.ident
            if not ident or ident.startswith(("name:", "sh.")):
                ident = await own.artist_id(connection, seed.name)
            if ident:
                names = await own.similar_artists(connection, ident, RELATED_LIMIT)
                batch.artists["navidrome", seed.key] = _neighbors(
                    seed, [Neighbor(n) for n in names]
                )

    async def by_name() -> None:
        assert lastfm is not None
        similar = Similarity(service.history)
        for seed in seeds:
            names = await similar.lastfm_artists(lastfm, seed.name, RELATED_LIMIT)
            batch.artists["lastfm", seed.key] = _neighbors(seed, [Neighbor(n) for n in names])

    batch = Batch()
    seconds = min(60.0, service.settings.run_seconds / 6)
    with anyio.move_on_after(seconds / 2):
        async with anyio.create_task_group() as group:
            group.start_soon(_optional, "navidrome", library)
            if lastfm is not None:
                group.start_soon(_optional, "lastfm", by_name)
            if catalog and external:
                group.start_soon(_optional, "catalog", lambda: _catalog(catalog, seeds, batch))
            for name in adapters:
                group.start_soon(_optional, name, lambda n=name: _external(n, seeds, batch))

    # Order is independent of which source answered first.
    order = {seed.key: i for i, seed in enumerate(seeds)}

    def priority(item: tuple[str, str]) -> tuple[int, str]:
        provider, key = item
        return order[key], provider

    batch.artists = {k: batch.artists[k] for k in sorted(batch.artists, key=priority)}
    batch.songs = {k: batch.songs[k] for k in sorted(batch.songs, key=priority)}
    if catalog and batch.artists and not batch.catalog_paused:
        with anyio.move_on_after(seconds / 2):
            await _optional("top songs", lambda: _top(catalog, batch, skip, min(depth, TOP_LIMIT)))
    service.related.keep(owner, context, batch)
    return batch

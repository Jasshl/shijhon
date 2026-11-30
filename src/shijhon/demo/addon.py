"""The demo catalog as an add-on: the add-on protocol's requests, answered from
``archive``. Served inside Shijhon at ``shijhon.demo.ADDRESS`` (``delivery.inprocess``).

``GET /manifest.json``, ``/search?q=&limit=``, ``/album/{id}``, ``/artist/{id}``,
``/stream/{id}``, and of the full-catalog extension ``/catalog/track/{id}``,
``/catalog/isrc/{isrc}`` (the music has no ISRCs: always none) and
``/catalog/artist/{id}/releases?cursor=`` (Shijhon's
``docs/reference/add-on-protocol.md``). It declares no catalog identity of its own, so its
items stay under the add-on's key.

- An album is an Archive item, by its identifier. It carries its license (``license``,
  ``licenseUrl``) and its page at the Archive (``sourceUrl``), which Shijhon shows as the
  release's credit.
- A track is one recording of an item (``archive.track_id``); its audio is the Archive's
  own file, which Shijhon fetches like any add-on's link.
- An artist is a creator's name: the ID carries the name (``artist_id``), so any credited
  name opens as an artist, with the releases the Archive lists under exactly that name.
- A search's tracks are those of its first albums (``TRACK_ALBUMS`` items are read for
  them), the ones whose title has the search's words first.

The Archive being busy is answered as "too many requests" with its ``Retry-After``; no
answer from it as an error. Neither names an address.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import anyio
import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from shijhon import __version__
from shijhon.delivery.netpolicy import USER_AGENT, PolicyTransport, Reach, Resolver, system_resolver
from shijhon.demo import NAME, SERVICE_ID
from shijhon.demo.archive import Archive, Release, Service, Track, Unavailable, words

log = logging.getLogger(__name__)

TRACK_ALBUMS = 3  # albums of a search whose tracks are read
SEARCH_DEFAULT = 20
SEARCH_MOST = 50
TOP_TRACKS = 10
REQUEST_SECONDS = 15.0
KEEPALIVE_SECONDS = 60.0  # an idle connection to the Archive is kept this long
MANIFEST: dict[str, Any] = {
    "id": SERVICE_ID,
    "name": NAME,
    "version": __version__,
    "description": (
        "Netlabel releases at the Internet Archive under the Creative Commons licenses "
        "their uploaders declared (CC BY, BY-SA, BY-ND, BY-NC, BY-NC-SA, BY-NC-ND, CC0). "
        "The NonCommercial ones allow no commercial use."
    ),
    "resources": ["search", "catalog", "fullcatalog", "stream"],
    "fullCatalog": {"clientArtwork": True},
    "settings": [],
}

Handler = Callable[[Request], Awaitable[Response]]


# An artist's ID carries the name, so that any credited name opens as an artist, also
# after a restart: "n" and the name in base32. Shijhon's own IDs leave an add-on's about
# 180 letters and digits, which is a name of ``NAME_BYTES`` bytes. A longer name's ID is
# "x", a digest of the whole name and the start of the name (``START_BYTES``, cut at a
# word): the name is found again among the names seen since the start, else by asking the
# Archive for creators that begin so.
NAME_BYTES = 110
START_BYTES = 60
_DIGEST = 26


def _b32(data: bytes) -> str:
    return base64.b32encode(data).decode().rstrip("=").lower()


def _unb32(text: str) -> bytes | None:
    try:
        return base64.b32decode(text.upper() + "=" * (-len(text) % 8))
    except (ValueError, TypeError):
        return None


def _digest(name: str) -> str:
    return _b32(hashlib.sha256(name.encode()).digest())[:_DIGEST]


def _start(name: str) -> str:
    """The start of a long name that its ID carries: whole words, when it has any."""
    cut = name.encode()[:START_BYTES].decode(errors="ignore")
    return cut.rsplit(" ", 1)[0] if " " in cut else cut


def artist_id(name: str) -> str:
    if len(name.encode()) <= NAME_BYTES:
        return "n" + _b32(name.encode())
    return "x" + _digest(name) + _b32(_start(name).encode())


def _valid(name: str) -> bool:
    return bool(name) and name == " ".join(name.split()) and len(name) <= 200


def artist_name(ident: str) -> str | None:
    """The name an artist's ID carries whole; None for a long name's ID (``long_name``)
    and for anything that is no ID of an artist."""
    raw = _unb32(ident[1:]) if ident[:1] == "n" else None
    try:
        name = raw.decode() if raw else ""
    except UnicodeDecodeError:
        return None
    return name if _valid(name) and artist_id(name) == ident else None


def long_name(ident: str) -> tuple[str, str] | None:
    """(the digest, the start) of a long name's ID; None for any other."""
    raw = _unb32(ident[1 + _DIGEST :]) if ident[:1] == "x" and len(ident) > 1 + _DIGEST else None
    try:
        start = raw.decode() if raw else ""
    except UnicodeDecodeError:
        return None
    return (ident[1 : 1 + _DIGEST], start) if start.strip() else None


class DemoAddon:
    """The add-on's application (``app``). ``reach`` and ``resolver``: where the Archive
    may be, and how its name is found (tests: a stand-in on this machine)."""

    def __init__(
        self,
        service: Service | None = None,
        *,
        http: httpx.AsyncClient | None = None,
        reach: Reach = Reach.PUBLIC,
        resolver: Resolver = system_resolver,
    ) -> None:
        self.service = service or Service()
        self.reach = reach
        self.resolver = resolver
        self._given = http  # (tests: a client of their own)
        self._http: httpx.AsyncClient | None = None
        self._archive: Archive | None = None
        self._long: dict[str, str] = {}  # long artist names seen, by their IDs
        self.app = Starlette(
            routes=[
                Route("/manifest.json", self._manifest),
                Route("/search", self._answering(self._search)),
                Route("/album/{ident}", self._answering(self._album)),
                Route("/artist/{ident}", self._answering(self._artist)),
                Route("/stream/{ident}", self._answering(self._stream)),
                Route("/catalog/track/{ident}", self._answering(self._track)),
                Route("/catalog/isrc/{isrc}", self._isrc),
                Route("/catalog/artist/{ident}/releases", self._answering(self._releases)),
            ],
            lifespan=self._lifespan,
        )

    @property
    def archive(self) -> Archive:
        if self._archive is None:
            # (Made at its first request, in the running event loop: one client under the
            # network policy, its connections kept between requests.)
            self._http = self._given or httpx.AsyncClient(
                transport=PolicyTransport(
                    self.reach,
                    resolver=self.resolver,
                    limits=httpx.Limits(
                        max_connections=8,
                        max_keepalive_connections=4,
                        keepalive_expiry=KEEPALIVE_SECONDS,
                    ),
                ),
                timeout=REQUEST_SECONDS,
                follow_redirects=True,
                max_redirects=5,
                headers={"user-agent": USER_AGENT},
            )
            self._archive = Archive(self._http, self.service)
        return self._archive

    @contextlib.asynccontextmanager
    async def _lifespan(self, app: Starlette) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        http, self._http, self._archive = self._http, None, None
        if http is not None:
            await http.aclose()

    # --- answers ------------------------------------------------------------------------

    def _answering(self, handler: Handler) -> Handler:
        async def answer(request: Request) -> Response:
            try:
                return await handler(request)
            except Unavailable as exc:
                if exc.retry_after is not None:
                    return JSONResponse(
                        {"error": "busy"},
                        429,
                        headers={"retry-after": str(max(1, round(exc.retry_after)))},
                    )
                log.info("demo catalog: %s", exc.reason)
                return JSONResponse({"error": "unavailable"}, 502)

        return answer

    def _artists(self, names: tuple[str, ...]) -> list[dict[str, str]]:
        listed = []
        for name in names:
            ident = artist_id(name)
            if ident[0] == "x" and len(self._long) < 5000:
                self._long[ident] = name
            listed.append({"id": ident, "name": name})
        return listed

    async def _named(self, ident: str) -> str | None:
        """The artist's name behind an ID: carried by the ID, or for a long name one seen
        since the start, else found among the Archive's creators that begin as it does."""
        name = artist_name(ident)
        if name is not None or ident in self._long:
            return name or self._long[ident]
        found = long_name(ident)
        if found is None:
            return None
        digest, start = found
        releases, _ = await self.archive.creators(start)
        for release in releases:
            for creator in release.artists:
                if _digest(creator) == digest and artist_id(creator) == ident:
                    self._long[ident] = creator
                    return creator
        return None

    def _album_item(self, release: Release) -> dict[str, Any]:
        item: dict[str, Any] = {
            "id": release.id,
            "title": release.title,
            "artist": release.artist,
            "artists": self._artists(release.artists),
            "artworkURL": self.archive.picture(release.id),
            "license": release.license.name,
            "licenseUrl": release.license.url,
            "sourceUrl": release.page,
        }
        if release.date:
            item["releaseDate"] = release.date
        if release.genres:
            item["genres"] = list(release.genres)
        if release.label:
            item["label"] = release.label
        return item

    def _track_item(self, release: Release, track: Track) -> dict[str, Any]:
        item: dict[str, Any] = {
            "id": track.id,
            "title": track.title,
            "artist": track.artist,
            "artists": self._artists((track.artist,)),
            "durationMs": max(1, round(track.seconds * 1000)),
            "album": {"id": release.id, "title": release.title},
            "artworkURL": self.archive.picture(release.id),
        }
        if track.number is not None:
            item["discNumber"], item["trackNumber"] = track.disc, track.number
        if release.date:
            item["releaseDate"] = release.date
        if track.genre:
            item["genres"] = [track.genre]
        return item

    def _with_tracks(self, release: Release) -> dict[str, Any]:
        return {
            **self._album_item(release),
            "trackCount": len(release.tracks),
            # Said when recordings are missing from the list (more than are read, one
            # without a length or in no format that plays): shown, never used to
            # complete an album someone owns part of.
            "incomplete": release.incomplete,
            "tracks": [self._track_item(release, track) for track in release.tracks],
        }

    async def _manifest(self, request: Request) -> Response:
        return JSONResponse(MANIFEST)

    async def _search(self, request: Request) -> Response:
        term = request.query_params.get("q", "")
        try:
            limit = int(request.query_params.get("limit", SEARCH_DEFAULT))
        except ValueError:
            limit = SEARCH_DEFAULT
        limit = min(max(limit, 1), SEARCH_MOST)
        releases = await self.archive.search(term, limit)
        read: dict[str, Release] = {}

        busy: list[Unavailable] = []
        gone: set[str] = set()

        async def one(release: Release) -> None:
            try:
                found = await self.archive.release(release.id)
            except Unavailable as exc:  # the albums are shown without this one's tracks
                if exc.retry_after is not None:
                    busy.append(exc)
                return
            if found is not None:
                read[release.id] = found
            else:
                gone.add(release.id)  # withdrawn, or nothing of it plays: not listed

        async with anyio.create_task_group() as group:
            for release in releases[:TRACK_ALBUMS]:
                group.start_soon(one, release)
        asked = [word.casefold() for word in words(term)]
        tracks: list[tuple[int, dict[str, Any]]] = []
        for release in releases[:TRACK_ALBUMS]:
            for track in read[release.id].tracks if release.id in read else ():
                title = track.title.casefold()
                named = all(word in title for word in asked)
                tracks.append((0 if named else 1, self._track_item(read[release.id], track)))
        if busy and not tracks:
            # No song could be read because the Archive said to wait: said as that, so
            # that Shijhon waits too, instead of as a search without songs.
            raise busy[0]
        tracks.sort(key=lambda pair: pair[0])  # (stable: the albums' order within each)
        names = dict.fromkeys(name for release in releases for name in release.artists)
        return JSONResponse(
            {
                "tracks": [item for _, item in tracks[:limit]],
                # (An album whose item was read is listed as that item says.)
                "albums": [
                    self._album_item(read.get(r.id, r)) for r in releases if r.id not in gone
                ],
                "artists": self._artists(tuple(names))[:limit],
            }
        )

    async def _album(self, request: Request) -> Response:
        release = await self.archive.release(request.path_params["ident"])
        if release is None:
            return JSONResponse({"error": "not found"}, 404)
        return JSONResponse(self._with_tracks(release))

    async def _track(self, request: Request) -> Response:
        found = await self.archive.track(request.path_params["ident"])
        if found is None:
            return JSONResponse({"error": "not found"}, 404)
        return JSONResponse(self._track_item(*found))

    async def _isrc(self, request: Request) -> Response:
        return JSONResponse({"tracks": []})

    async def _artist(self, request: Request) -> Response:
        name = await self._named(request.path_params["ident"])
        if name is None:
            return JSONResponse({"error": "not found"}, 404)
        releases, more = await self.archive.by_artist(name)
        top: list[dict[str, Any]] = []
        if releases:
            try:
                first = await self.archive.release(releases[0].id)
            except Unavailable:
                first = None
            if first is not None:
                top = [self._track_item(first, track) for track in first.tracks[:TOP_TRACKS]]
        answer: dict[str, Any] = {
            "id": artist_id(name),
            "name": name,
            "albums": [self._album_item(release) for release in releases],
            "topTracks": top,
        }
        if more:
            answer["releasesNext"] = "2"
        return JSONResponse(answer)

    async def _releases(self, request: Request) -> Response:
        name = await self._named(request.path_params["ident"])
        cursor = request.query_params.get("cursor", "")
        if name is None or not cursor.isdigit() or not 2 <= int(cursor) <= 50:
            return JSONResponse({"error": "not found"}, 404)
        releases, more = await self.archive.by_artist(name, int(cursor))
        return JSONResponse(
            {
                "albums": [self._album_item(release) for release in releases],
                "next": str(int(cursor) + 1) if more else None,
            }
        )

    async def _stream(self, request: Request) -> Response:
        found = await self.archive.track(request.path_params["ident"])
        if found is None:
            return JSONResponse({"error": "not found"}, 404)
        release, track = found
        return JSONResponse({"url": self.archive.link(release, track), "format": track.format})

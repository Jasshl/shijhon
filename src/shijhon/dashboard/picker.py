"""Choose starting points for a mix without opening or saving any music."""

from __future__ import annotations

import csv
import io
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import anyio
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from shijhon.catalog.base import ARTISTS, TRACKS, CatalogError, search
from shijhon.collection.contracts import CollectionError, Query
from shijhon.dashboard import collection as collection_pages
from shijhon.dashboard.auth import Session, same
from shijhon.dashboard.core import HEADERS
from shijhon.playlists.model import Suggestion, is_text
from shijhon.views.additions import nobody
from shijhon.views.ids import song_id

if TYPE_CHECKING:
    from collections.abc import Mapping

    from shijhon.dashboard.app import Dashboard

LIMIT = 8  # per kind and source


def songs_text(songs: list[Suggestion]) -> str:
    output = io.StringIO()
    writer = csv.writer(output, delimiter="|", lineterminator="\n")
    for song in songs:
        writer.writerow(
            [song.artist, song.title, song.album, song.version][
                : 4 if song.version else 3 if song.album else 2
            ]
        )
    return output.getvalue().strip()


def prefill(params: Mapping[str, str]) -> dict[str, str]:
    """A link may propose one artist or one song. It can't change other rules."""
    artist = params.get("artist", "")
    if not artist.strip() or len(artist) > 300 or not is_text(artist):
        return {}
    if "song" not in params:
        return {"seed_artists": artist.strip()}
    try:
        song = Suggestion(artist=artist, title=params["song"], album=params.get("album", ""))
    except ValueError:
        return {}
    return {"seed_songs": songs_text([song])}


class Pages:
    def __init__(self, dashboard: Dashboard) -> None:
        self.dashboard = dashboard

    def routes(self) -> list[Route]:
        return [Route("/discovery/picker", self.dashboard._personal_api(self.results))]

    async def results(self, request: Request, session: Session) -> JSONResponse:
        if not same(request.headers.get("x-shijhon-page", ""), session.csrf):
            return JSONResponse(
                {"message": "Your sign-in changed. Reload this page before searching."},
                status_code=403,
                headers=HEADERS,
            )
        term = request.query_params.get("q", "").strip()
        if not term or len(term) > 200 or not is_text(term):
            return JSONResponse(
                {"message": "Enter an artist or song of up to 200 characters."},
                status_code=400,
                headers=HEADERS,
            )

        services = self.dashboard.services
        catalog = services and services.catalog
        collection = services and services.collection
        local: list[dict[str, str]] = []
        remote: list[dict[str, str]] = []
        warnings: list[str] = []

        def preview(track: dict[str, Any]) -> str:
            reference = self.dashboard.env.globals.get("song_ref")
            key = reference(session, track) if track and callable(reference) else ""
            return f"{self.dashboard.path}/songs/{key}" if key else ""

        async def library_results() -> None:
            if not services or not collection:
                return
            library = str(services.navidrome.library_id)
            try:
                with anyio.fail_after(5):
                    for kind in ("artist", "song"):
                        query = Query(
                            pool="personal", view="all", search=term, scope=kind, limit=LIMIT
                        )
                        listing = await collection.browse(session.user_id, library, query)
                        tracks = {}
                        if kind == "song" and listing["rows"]:
                            keys = [row["item_key"] for row in listing["rows"]]
                            tracks = await collection_pages.song_rows(collection, library, keys)
                        for row in listing["rows"]:
                            cover = row["artwork_id"]
                            art = (
                                f"{self.dashboard.path}/collection/artwork/{quote(cover, safe='')}"
                                if cover
                                else ""
                            )
                            item = {"artist": row["artist"], "artwork": art, "source": "Collection"}
                            if kind == "song":
                                item.update(
                                    song=row["title"],
                                    album=row["album"] or "",
                                    preview=preview(tracks.get(row["item_key"], {})),
                                )
                            local.append(item)
            except (CollectionError, TimeoutError):
                warnings.append("Your collection could not be searched.")

        async def catalog_results() -> None:
            if not catalog:
                return
            try:
                with anyio.fail_after(5):
                    found = await search(catalog, term, LIMIT, ARTISTS | TRACKS)
            except (CatalogError, TimeoutError):
                warnings.append("The catalog could not be searched.")
                return
            artwork = self.dashboard.env.globals.get("artwork_path")
            for artist in found.artists[:LIMIT]:
                art = artwork(session.csrf, "artist", str(artist.ref)) if callable(artwork) else ""
                remote.append({"artist": artist.name, "artwork": art, "source": "Catalog"})
            for song in found.songs[:LIMIT]:
                art = artwork(session.csrf, "song", str(song.ref)) if callable(artwork) else ""
                remote.append(
                    {
                        "artist": song.artist,
                        "song": song.title,
                        "album": song.album_title or "",
                        "preview": preview(
                            {
                                "id": song_id(song.ref),
                                "title": song.title,
                                "artist": song.artist,
                                "album": song.album_title or "",
                                "duration": song.seconds,
                                "isrc": song.isrc or "",
                                "release": str(song.album) if song.album else "",
                                "explicit": song.explicit,
                                "clean": song.clean,
                            }
                        ),
                        "artwork": art,
                        "source": "Catalog",
                    }
                )

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(library_results)
            tasks.start_soon(catalog_results)

        # Prefer local artwork and labels if both sources found the same music.
        artists: dict[str, dict[str, str]] = {}
        songs: dict[str, dict[str, str]] = {}
        for item in local + remote:
            fields = prefill(item)
            if not fields or nobody(item["artist"]):
                continue
            key, value = next(iter(fields.items()))
            group = songs if key == "seed_songs" else artists
            group.setdefault(value.casefold(), {**item, "value": value})
        return JSONResponse(
            {
                "artists": list(artists.values()),
                "songs": list(songs.values()),
                "warning": " ".join(warnings),
            },
            headers=HEADERS,
        )

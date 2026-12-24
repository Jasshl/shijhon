"""Music and outstanding decisions for the signed-in account."""

from __future__ import annotations

import secrets
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from shijhon.dashboard.auth import Session, same
from shijhon.dashboard.core import HEADERS, Flash
from shijhon.dashboard.history import results
from shijhon.playlists.discovery import suggestions
from shijhon.playlists.model import PlaylistError, Track
from shijhon.playlists.presets import PRESETS, preset_definition
from shijhon.playlists.service import Playlists
from shijhon.taste.steering import Settings
from shijhon.views.entries import album_name
from shijhon.views.ids import album_id

if TYPE_CHECKING:
    from shijhon.dashboard.playlists import Pages as PlaylistsPages

HOME_SONGS = 6
HOME_FAILURES = 3
FAILURES_PER_PAGE = 20
RELEASES = "new_from_artists"


def starters(listed: list[dict[str, Any]], prefs: Settings) -> list[dict[str, Any]]:
    """One named entry per mix. An existing playlist always opens its current page."""
    existing: dict[str, str] = {}
    for item in listed:
        key = RELEASES if item["new_music"] else item.get("preset")
        if key:
            existing.setdefault(key, item["href"])
    return [
        {
            "key": key,
            "name": name,
            "needs_learning": prefs.stop_learning
            and key in ("on_repeat", "rediscover", "hidden_gems"),
            "href": existing.get(key),
            "request_key": secrets.token_hex(16),
            "daily": (
                prefs.new_music == "rolling"
                if key == RELEASES
                else preset_definition(key).cadence == "daily"
            ),
        }
        for key, name in {**PRESETS, RELEASES: "New from your artists"}.items()
    ]


async def recent(service: Playlists, owner: str) -> list[dict[str, Any]]:
    """Recent is a listening record, independent of choices about personalization."""
    library = service.requests.library
    # Keep the bounded listens on the outside of both joins. Otherwise SQLite
    # can scan every song in the library to group the last 150 plays.
    rows = await service.repo.store.fetchall(
        "WITH latest AS (SELECT song_id, played_at FROM taste_plays WHERE owner_id=?"
        " ORDER BY played_at DESC LIMIT 100),"
        " imported AS (SELECT track_key, played_at FROM collection_history"
        " WHERE owner_id=? AND library_id=? AND played_at>0 ORDER BY played_at DESC LIMIT 50),"
        " listens AS (SELECT * FROM latest UNION ALL"
        " SELECT t.song_id,h.played_at FROM imported h CROSS JOIN collection_tracks t"
        " ON t.library_id=? AND t.track_key=h.track_key AND t.present=1)"
        " SELECT t.song_id AS id,t.artist,t.title,t.album,max(l.played_at) AS played"
        " FROM listens l CROSS JOIN collection_tracks t ON t.song_id=l.song_id"
        " AND t.library_id=? AND t.present=1 WHERE t.artist<>'' AND t.title<>''"
        " GROUP BY t.song_id ORDER BY played DESC,t.song_id LIMIT ?",
        [owner, owner, library, library, library, HOME_SONGS],
    )
    return [dict(row) for row in rows]


class Pages:
    def __init__(self, playlists: PlaylistsPages):
        self.playlists = playlists
        self.dashboard = playlists.dashboard

    def routes(self) -> list[Route]:
        page = self.dashboard._personal_page
        return [
            Route("/home", page(self.index)),
            Route("/home/dismiss", page(self.dismiss), methods=["POST"]),
            Route("/home/history", page(self.history)),
            Route("/home/suggestions", page(self.songs)),
        ]

    async def dismiss(self, request: Request, session: Session) -> Response:
        form = request.state.form
        through = "through" in form
        value = form.get("through" if through else "notice", "")
        if (
            (through and "notice" in form)
            or not value.isdecimal()
            or len(value) > 19
            or not 0 < int(value) < 2**63
        ):
            return Response(status_code=400, headers=HEADERS)
        count = await self.playlists.dismiss_failures(session.user_id, int(value), through=through)
        words = (
            "Dismissed one failure."
            if count == 1
            else f"Dismissed {count} failures."
            if count
            else "No matching failures left to dismiss."
        )
        self.dashboard._remember(session, Flash(page="home", words=words))
        start = form.get("offset", "")
        query = (
            f"?failures={int(start)}"
            if not through and len(start) <= 7 and start.isdecimal()
            else ""
        )
        return self.dashboard._see(f"/home{query}#dismissed")

    async def index(self, request: Request, session: Session) -> Response:
        owner = session.user_id
        service = self.dashboard.services.playlists if self.dashboard.services else None
        connection = await service.repo.connection(owner) if service else None
        connected = bool(connection and connection.user_id == owner)
        listed = await self.playlists.listing(owner, home=True) if connected else []
        start = request.query_params.get("failures", "")
        expanded = len(start) <= 7 and start.isdecimal()
        offset = int(start) if expanded else 0
        limit = FAILURES_PER_PAGE if expanded else HOME_FAILURES
        failures = await self.playlists.failures(owner, offset, limit) if connected else []
        if offset and not failures:
            # Dismissing the last row on a later page can empty it.
            offset = 0
            failures = await self.playlists.failures(owner, 0, limit) if connected else []
        mixes = [item for item in listed if item["mix"]]
        prefs = Settings()
        releases = []
        follows = False
        played = []
        if service:
            played = await recent(service, owner)
            if service.taste:
                prefs = await service.taste.steering.settings(owner)
            if service.new_releases and (await service.new_releases.status(owner)).enabled:
                follows = True
                # These are the same ranked picks the listener sees in the music app.
                for album in (await service.new_releases.newest(owner, session.username))[:4]:
                    releases.append(
                        {
                            "id": album_id(album.ref),
                            "title": album_name(album),
                            "artist": album.artist,
                        }
                    )
        return await self.dashboard._render(
            "home.html",
            session=session,
            current="home",
            connected=connected,
            follows=follows,
            reviews=[item for item in listed if item["attention"] and not item["failed"]],
            failures=failures,
            failure_offset=offset if expanded else None,
            failure_limit=limit,
            notice=self.dashboard._flash_for(session, "home"),
            mixes=[item for item in mixes if not item["attention"]][:6],
            starters=starters(mixes, prefs),
            recent=played,
            releases=releases,
            picks=None,
            prefs=prefs,
        )

    async def history(self, request: Request, session: Session) -> Response:
        service = self.dashboard.services.playlists if self.dashboard.services else None
        return await self.dashboard._render(
            "history.html",
            session=session,
            current="home",
            **await results(service, session.user_id, request.query_params),
        )

    async def songs(self, request: Request, session: Session) -> Response:
        """Load the local recommendation pool separately from the landing page."""
        fragment = request.query_params.get("part") == "songs"
        if fragment and not same(request.headers.get("x-shijhon-page", ""), session.csrf):
            return Response(status_code=403, headers=HEADERS)
        picks: list[Track] = []
        error = ""
        try:
            connection = await self.playlists.owned_connection(session)
            picks = await suggestions(self.playlists.service, connection, HOME_SONGS, playable=True)
        except PlaylistError as exc:
            error = str(exc)
        return await self.dashboard._render(
            "_home_songs.html" if fragment else "home_songs.html",
            session=session,
            current="home",
            fragment=fragment,
            picks=picks,
            error=error,
        )

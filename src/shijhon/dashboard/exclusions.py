"""The listener's own exclusions. Only the signed-in account reads Navidrome."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

import anyio
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from shijhon.dashboard.auth import Session
from shijhon.dashboard.core import HEADERS, Flash
from shijhon.playlists.model import PlaylistError, Track, is_text
from shijhon.taste.account import dicts
from shijhon.taste.exclusions import Exclusions

if TYPE_CHECKING:
    from shijhon.dashboard.playlists import Pages as Playlists

PATH = "/discovery/exclusions"
READ_SECONDS = 12
SONGS = 30


def _track(song: dict[str, Any]) -> Track:
    return Track(id=song["id"], artist=song["artist"], title=song["title"])


def _snapshot(playlist: dict[str, Any], item: str) -> tuple[str, list[Track], dict[str, str]]:
    """Do not replace an earlier snapshot with a partial response."""
    rows = playlist.get("entry", [])
    if (
        playlist.get("id") != item
        or not isinstance(rows, list)
        or playlist.get("songCount") != len(rows)
        or any(not isinstance(s, dict) or not s.get("id") for s in rows)
    ):
        raise PlaylistError("Navidrome didn't return the complete playlist. Try again.")
    if not rows:
        raise PlaylistError("This playlist is empty. Choose a playlist with songs.")
    name = str(playlist.get("name") or "Untitled playlist")
    albums = {s["id"]: str(s["albumId"]) for s in rows if s.get("albumId")}
    return name, [_track(s) for s in rows], albums


class Pages:
    def __init__(self, playlists: Playlists) -> None:
        self.playlists = playlists
        self.dashboard = playlists.dashboard

    def routes(self) -> list[Route]:
        return [Route(PATH, self.dashboard._personal_page(self.page), methods=["GET", "POST"])]

    async def change(self, session: Session, exclusions: Exclusions, form: dict[str, str]) -> str:
        action = form.get("action")
        owner = session.user_id
        if action == "undo":
            if await exclusions.undo(owner, form["token"]):
                return "Exclusion removed."
            return "This exclusion has already changed."
        item = form["item"]
        if action not in ("song", "playlist", "refresh") or not item or not is_text(item):
            raise ValueError
        with anyio.fail_after(READ_SECONDS):
            connection = await self.playlists.owned_connection(session)
            client = self.playlists.service.client
            reply = await client.call(
                connection, "getSong" if action == "song" else "getPlaylist", [("id", item)]
            )
        if action == "song":
            row = reply.get("song")
            if not isinstance(row, dict) or row.get("id") != item:
                raise ValueError
            song = _track(row)
            token = await exclusions.save(
                owner,
                "song",
                item,
                f"{song.title} · {song.artist}",
                [song],
                albums={item: str(row.get("albumId") or "")},
            )
            return "Song excluded." if token else "This song is already excluded."
        playlist = reply.get("playlist")
        if not isinstance(playlist, dict):
            raise ValueError
        name, songs, albums = await anyio.to_thread.run_sync(_snapshot, playlist, item)
        previous = form["token"] if action == "refresh" else ""
        if action == "refresh" and not previous:
            raise ValueError
        token = await exclusions.save(
            owner, "playlist", item, name, songs, refresh=previous, albums=albums
        )
        if previous:
            return "Exclusion updated to match the playlist's current songs."
        return "Playlist songs excluded." if token else "This playlist is already excluded."

    async def page(self, request: Request, session: Session) -> Response:
        services = self.dashboard.services
        if not services or not services.taste:
            return Response(status_code=503, headers=HEADERS)
        exclusions = services.taste.exclusions
        if request.method == "POST":
            form = request.state.form
            try:
                message = await self.change(session, exclusions, form)
                flash = Flash(page="exclusions", words=message)
            except (KeyError, ValueError, TimeoutError, PlaylistError) as exc:
                message = (
                    str(exc)
                    if isinstance(exc, PlaylistError)
                    else ("Couldn't read this choice. Try again.")
                )
                flash = Flash(page="exclusions", words=message, tone="error")
            self.dashboard._remember(session, flash)
            query = urlencode({"q": form["q"][:200]}) if form.get("q") else ""
            return self.dashboard._see(PATH + ("?" + query if query else ""))

        choices = await exclusions.choices(session.user_id)
        active = {row["item_id"] for row in choices if row["kind"] == "playlist"}
        query = request.query_params.get("q", "")[:200].strip()
        offset = request.query_params.get("offset", "0")[:7]
        start = int(offset) if offset.isdecimal() else 0
        playlists = []
        songs: list[dict[str, Any]] = []
        error = ""
        try:
            with anyio.fail_after(READ_SECONDS):
                connection = await self.playlists.owned_connection(session)
                client = self.playlists.service.client
                data = (await client.call(connection, "getPlaylists")).get("playlists")
                for p in dicts(data.get("playlist") if isinstance(data, dict) else None):
                    if p.get("id") and p["id"] not in active:
                        playlists.append(p)
                playlists.sort(key=lambda p: str(p.get("name", "")).casefold())
                if query and is_text(query):
                    result = await client.call(
                        connection,
                        "search3",
                        [
                            ("query", query),
                            ("songCount", str(SONGS + 1)),
                            ("songOffset", str(start)),
                            ("musicFolderId", services.taste.profiles.library_id),
                            ("albumCount", "0"),
                            ("artistCount", "0"),
                        ],
                    )
                    found = result.get("searchResult3")
                    if isinstance(found, dict):
                        songs = [
                            s
                            for s in dicts(found.get("song"))
                            if s.get("id") and s.get("title") and s.get("artist")
                        ]
        except (PlaylistError, TimeoutError):
            error = "Couldn't load your music. You can still undo an exclusion."
        return await self.dashboard._render(
            "exclusions.html",
            session=session,
            current="discovery",
            choices=choices,
            playlists=playlists,
            query=query,
            songs=songs[:SONGS],
            error=error,
            individual={row["item_id"] for row in choices if row["kind"] == "song"},
            previous=max(0, start - SONGS) if start else None,
            following=start + SONGS if len(songs) > SONGS else None,
            notice=self.dashboard._flash_for(session, "exclusions"),
        )

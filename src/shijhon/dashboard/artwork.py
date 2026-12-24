"""Private dashboard images from the same getCoverArt path as music apps.

Published playlists use Navidrome's cover. A preview has no playlist yet, so
the browser lays out the first distinct album covers without changing the library.
"""

from __future__ import annotations

import hmac
import json
import re
import secrets
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

import anyio
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route
from starlette.types import Message

from shijhon.catalog.artwork import raster_type
from shijhon.collection.reader import COVER_BYTES
from shijhon.dashboard.auth import Session, same
from shijhon.dashboard.core import HEADERS
from shijhon.playlists.model import Connection, PlaylistError
from shijhon.views.ids import CatalogId

if TYPE_CHECKING:
    from shijhon.dashboard.app import Dashboard
    from shijhon.dashboard.playlists import Pages as Playlists


_KINDS = {"album": "al", "song": "tr", "artist": "ar"}
_NATIVE = re.compile(r"[A-Za-z0-9_-]{1,100}")


def image_id(kind: str, ident: str) -> str:
    """Only media references, never artwork URLs supplied by a browser."""
    if not ident or kind not in _KINDS or len(ident) > 250:
        return ""
    tag = _KINDS[kind]
    if _NATIVE.fullmatch(ident):
        return f"{'mf' if kind == 'song' else tag}-{ident}"
    if ":" in ident:
        ident = f"sh.{tag}.{ident.replace(':', '.', 1)}"
    catalog = CatalogId.parse(ident)
    return ident if catalog and catalog.kind == tag else ""


def tiles(songs: list[dict[str, Any]]) -> list[str]:
    """Album references identify catalog releases. Native selections have song IDs."""
    found: dict[object, str] = {}
    for song in songs:
        release = song.get("release")
        album = song.get("album")
        cover = image_id("album", release) if release else ""
        cover = cover or image_id("song", song["id"])
        if cover:
            key = release or ((song.get("artist"), album) if album else cover)
            found.setdefault(key, cover)
            if len(found) == 4:
                break
    return list(found.values())


async def _image(
    dashboard: Dashboard, connection: Connection, ident: str, request: Request
) -> Response:
    """Keep the saved token inside the proxy. Reject redirects, partial and active content."""
    body = urlencode(
        {
            "u": connection.username,
            "s": connection.salt.get_secret_value(),
            "t": connection.token.get_secret_value(),
            "v": "1.16.1",
            "c": "Shijhon",
            "id": ident,
            "size": 300,
        }
    ).encode()
    sent = False
    complete = False
    data = bytearray()

    async def receive() -> Message:
        nonlocal sent
        if sent:
            return await request.receive()
        sent = True
        return {"type": "http.request", "body": body}

    async def send(message: Message) -> None:
        nonlocal complete
        if message["type"] == "http.response.start":
            if message["status"] != 200:
                scope.cancel()
        elif message["type"] == "http.response.body":
            chunk = message.get("body", b"")
            if len(data) + len(chunk) > COVER_BYTES:
                scope.cancel()
                return
            data.extend(chunk)
            complete = not message.get("more_body")

    with anyio.CancelScope() as scope:
        await dashboard.host.proxy(
            {
                "type": "http",
                "method": "POST",
                "scheme": request.url.scheme,
                "http_version": "1.1",
                "path": "/rest/getCoverArt",
                "raw_path": b"/rest/getCoverArt",
                "query_string": b"",
                "headers": [
                    (b"content-type", b"application/x-www-form-urlencoded"),
                    (b"content-length", str(len(body)).encode()),
                ],
                "client": request.scope.get("client"),
                "server": request.scope.get("server"),
            },
            receive,
            send,
        )
    image = bytes(data)
    if complete and not scope.cancel_called and (mime := raster_type(image)):
        return Response(image, media_type=mime, headers=HEADERS)
    return Response(status_code=404, headers=HEADERS)


class Pages:
    def __init__(self, playlists: Playlists) -> None:
        self.playlists = playlists
        self.dashboard = playlists.dashboard
        self._key = secrets.token_bytes(32)
        self._limit = anyio.CapacityLimiter(6)
        self.dashboard.env.globals["artwork_path"] = self.artwork_path

    def routes(self) -> list[Route]:
        image = self.dashboard._personal_api(self.image)
        return [
            Route("/artwork/item/{proof}/{cover}", image),
            Route("/artwork/mix/{mix}", image),
            Route("/artwork/mix/{mix}/{slot:int}", image),
        ]

    def _proof(self, csrf: str, cover: str) -> str:
        # Bind the ID to the session that saw it, without exposing its form token.
        return hmac.digest(self._key, f"{csrf}\0{cover}".encode(), "sha256").hex()

    def artwork_path(self, csrf: str, kind: str, ident: str) -> str:
        cover = image_id(kind, ident)
        if not cover or not csrf:
            return ""
        return f"{self.dashboard.path}/artwork/item/{self._proof(csrf, cover)}/{cover}"

    async def _mix(self, owner: str, mix: str, slot: int | None) -> str:
        row = await self.playlists.service.repo.store.fetchone(
            "SELECT m.playlist_id, CASE WHEN a.state='preview' THEN"
            " json_extract(a.data,'$.selected') END AS preview FROM playlist_mixes m"
            " LEFT JOIN playlist_runs a ON a.id=(SELECT id FROM playlist_runs"
            " WHERE mix=m.id ORDER BY created DESC LIMIT 1)"
            " WHERE m.owner=? AND m.id=? AND json_extract(m.definition,'$.mode')='discovery'",
            [owner, mix],
        )
        if not row:
            return ""
        if slot is None:
            native = row["playlist_id"]
            return f"pl-{native}" if native and _NATIVE.fullmatch(native) else ""
        if slot < 4 and row["preview"] and (covers := tiles(json.loads(row["preview"]))):
            return covers[slot % len(covers)]
        return ""

    async def image(self, request: Request, session: Session) -> Response:
        params = request.path_params
        try:
            if "mix" in params:
                ident = await self._mix(session.user_id, params["mix"], params.get("slot"))
            else:
                ident = params["cover"]
                if not same(params["proof"], self._proof(session.csrf, ident)):
                    ident = ""
            if ident:
                with anyio.fail_after(7):
                    async with self._limit:
                        connection = await self.playlists.owned_connection(session)
                        return await _image(self.dashboard, connection, ident, request)
        except (PlaylistError, TimeoutError):
            pass
        return Response(status_code=404, headers=HEADERS)

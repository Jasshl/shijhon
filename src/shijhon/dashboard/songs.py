"""Private playback and feedback on songs the dashboard has already shown.

The server seals each row for its session. An action never takes an ID, a track
snapshot or an owner from the form. Opening a list does not open any audio.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from cryptography.fernet import Fernet, InvalidToken
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from shijhon.dashboard.auth import Session
from shijhon.dashboard.preview import PRIVATE, SongAudio
from shijhon.locks import KeyedLocks
from shijhon.playlists.model import PlaylistError, Track
from shijhon.taste.steering import SteeringError
from shijhon.views.ids import CatalogId

if TYPE_CHECKING:
    from shijhon.dashboard.playlists import Pages as Playlists


ROW_SECONDS = 3600
ACTIONS = ("love", "more", "less", "snooze", "hide_song", "hide_artist", "exclude")
_FIELDS = {"id", "artist", "title", "album", "duration", "isrc", "explicit", "clean", "release"}
EXPIRED = "This song link expired. Reload the list and choose the song again."


class Pages:
    def __init__(self, playlists: Playlists) -> None:
        self.playlists = playlists
        self.dashboard = playlists.dashboard
        self.dashboard.env.globals["song_ref"] = self.reference
        self.seal = Fernet(Fernet.generate_key())
        self.locks = KeyedLocks()

    def routes(self) -> list[Route]:
        return [
            Route(
                "/songs/{key}", self.dashboard._personal_page(self.song), methods=["GET", "POST"]
            ),
            Route(
                "/songs/{key}/preview", self.dashboard._personal_api(self.audio), methods=["GET"]
            ),
        ]

    def reference(self, session: Session, row: Track | Mapping[str, Any]) -> str:
        """Keep the minimal recording snapshot, even for an old mix or a catalog song.
        No growing table of outstanding links and no eviction when paging a long list.
        """
        if not session.user_id:
            return ""
        if isinstance(row, Track):
            track = row
        else:
            try:
                track = Track.model_validate({k: row[k] for k in _FIELDS if k in row})
            except ValueError:
                return ""
        catalog = CatalogId.parse(track.id)
        if not (catalog and catalog.kind == "tr") and not re.fullmatch(
            r"[A-Za-z0-9_-]{1,300}", track.id
        ):
            return ""
        data = track.model_dump(include=_FIELDS, exclude_defaults=True)
        payload = json.dumps([session.token_hash, session.user_id, data], ensure_ascii=False)
        return self.seal.encrypt(payload.encode()).decode()

    def track(self, session: Session, key: str) -> Track | None:
        try:
            token, owner, data = json.loads(self.seal.decrypt(key, ttl=ROW_SECONDS))
        except (InvalidToken, ValueError):
            return None
        if session.token_hash != token or session.user_id != owner:
            return None
        return Track.model_validate(data)

    async def audio(self, request: Request, session: Session) -> Response:
        """Verify the current grant and the saved sign-in on every range request."""
        key = request.path_params["key"]
        track = self.track(session, key)
        if track is None:
            return Response(status_code=404, headers=PRIVATE)
        try:
            connection = await self.playlists.owned_connection(session)
            if not track.id.startswith("sh.tr."):
                await self.playlists.service.native_track(connection, track.id, library_bound=False)
            return SongAudio(self.dashboard, connection, track.id)
        except PlaylistError:
            return Response(status_code=403, headers=PRIVATE)

    async def react(
        self, session: Session, key: str, track: Track, form: dict[str, str]
    ) -> tuple[str, str]:
        from shijhon.dashboard.discovery import song_feedback, undo_feedback
        from shijhon.taste.exclusions import exclude_song, undo_exclusion

        services = self.dashboard.services
        if not services or not services.taste:
            raise SteeringError("Your taste is unavailable. Try again shortly.")
        taste, owner = services.taste, session.user_id
        action = form.get("action")
        row = hashlib.sha256(key.encode()).hexdigest()
        if action == "undo":
            try:
                ref, excluded, token = json.loads(
                    self.seal.decrypt(form.get("undo", ""), ttl=ROW_SECONDS)
                )
            except (InvalidToken, ValueError):
                raise SteeringError("This change can no longer be undone here.") from None
            if ref != row:
                raise SteeringError("Choose Undo beside the song you changed.")
            revert = undo_exclusion if excluded else undo_feedback
            if not await revert(taste, owner, token):
                raise SteeringError("This choice has already changed.")
            return "Change undone.", ""
        if action not in ACTIONS:
            raise SteeringError("Choose an action for this song.")
        if action == "exclude":
            message, token = await exclude_song(taste, owner, track)
        else:
            message, token = await song_feedback(taste, owner, track, action)
        if not token:
            return message, ""
        undo = json.dumps([row, action == "exclude", token]).encode()
        return message, self.seal.encrypt(undo).decode()

    async def song(self, request: Request, session: Session) -> Response:
        """The enhanced menu gets its answer in place. The same actions and native
        audio controls are on a page for browsers without scripting.
        """
        key = request.path_params["key"]
        track = self.track(session, key)
        message = undo = ""
        status = 200
        if track is None:
            status, message = 404, EXPIRED
        elif request.method == "POST":
            try:
                async with self.locks.hold("feedback:" + key):
                    message, undo = await self.react(session, key, track, request.state.form)
            except (SteeringError, PlaylistError) as exc:
                status, message = 400, str(exc)
        if request.headers.get("accept") == "application/json":
            return JSONResponse({"message": message, "undo": undo}, status, headers=PRIVATE)
        response = await self.dashboard._render(
            "song.html",
            session=session,
            current="discovery",
            status_code=status,
            key=key,
            track=track,
            message=message,
            undo=undo,
            error=status >= 400,
        )
        response.headers["referrer-policy"] = "no-referrer"
        return response

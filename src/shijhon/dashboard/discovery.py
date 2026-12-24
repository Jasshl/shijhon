"""The listener's own Discovery pages. A page reads stored results. Only starting a
Tune session asks for new suggestions, and only its audio control opens a stream.
"""

from __future__ import annotations

import json
import secrets
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import anyio
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from shijhon.dashboard.auth import Session
from shijhon.dashboard.core import HEADERS, Flash
from shijhon.dashboard.preview import SongAudio
from shijhon.matching.normalize import featured_names, fold
from shijhon.playlists.model import PlaylistError, Track, is_text
from shijhon.taste import Taste, library
from shijhon.taste.genres import genres
from shijhon.taste.steering import SteeringError
from shijhon.views.ids import CatalogId

if TYPE_CHECKING:
    from shijhon.dashboard.playlists import Pages as Playlists

GENRES = (
    "Alternative",
    "Ambient",
    "Blues",
    "Classical",
    "Country",
    "Dance",
    "Electronic",
    "Folk",
    "Hip hop",
    "House",
    "Indie",
    "Jazz",
    "Metal",
    "Pop",
    "R&B",
    "Rock",
    "Soul",
)
BATCH_SIZE = 5
BATCH_SECONDS = 900
BATCHES = 100
ARTISTS_PER_PAGE = 30


@dataclass
class Batch:
    session: str
    expires: float
    tracks: list[Track]
    index: int = 0
    revision: int = 0
    last: tuple[str, str] | None = None  # message and immediate Undo
    lock: anyio.Lock = field(default_factory=anyio.Lock)


async def lead_artist(taste: Taste, owner: str, track: Track, native: str = "") -> str:
    return (await _lead(taste, owner, track, native))[0]


async def _lead(taste: Taste, owner: str, track: Track, native: str = "") -> tuple[str, str]:
    if not native and (catalog := CatalogId.parse(track.id)) and catalog.kind == "tr":
        linked = await taste.store.fetchone(
            "SELECT song_id FROM track_links WHERE track_ref=?", [str(catalog.ref)]
        )
        if linked:
            native = str(linked[0])
    song = native or track.id
    indexed = await library.songs(taste.store, taste.profiles.library_id, [song])
    if song in indexed and indexed[song].lead:
        return indexed[song].artists[0]
    lead = (featured_names(track.artist) or [track.artist])[0]
    artists = await taste.profiles.artists(owner)
    key = "name:" + fold(lead)
    aliases = library.artist_aliases((a.artist_id, a.name) for a in artists)
    return aliases.get(key) or key, lead


async def song_feedback(taste: Taste, owner: str, track: Track, action: str) -> tuple[str, str]:
    """Apply a choice to a song resolved by the server for this listener."""
    steering = taste.steering
    song = f"{track.title} · {track.artist}"
    if action == "snooze":
        ident = await steering.snooze(owner, track.id, song, track=track)
        if ident is None:
            return f"“{track.title}” is already hidden.", ""
        return f"Hidden “{track.title}” for 30 days.", f"snooze:{ident}"
    if action in ("love", "not_for_me"):
        ident = await steering.react(
            owner,
            action,
            "song",
            track.id,
            name=song,
            artist_id=await lead_artist(taste, owner, track),
            track=track,
        )
        message = (
            f"Loved “{track.title}”."
            if action == "love"
            else f"Marked “{track.title}” as Not for me."
        )
    elif action == "hide_song":
        ident = await steering.react(owner, "hide", "song", track.id, name=song, track=track)
        message = f"“{track.title}” won't be suggested again."
    elif action in ("more", "less", "hide_artist"):
        artist, name = await _lead(taste, owner, track)
        choice, message = {
            "more": ("boost", f"You'll get more suggestions from {name}."),
            "less": ("turn_off", f"You'll get fewer suggestions from {name}."),
            "hide_artist": ("hide", f"{name} won't be suggested again."),
        }[action]
        ident = await steering.react(owner, choice, "artist", artist, name=name)
    else:
        raise SteeringError("Choose a reaction.")
    if ident is None:
        return "That choice is already in effect.", ""
    return message, f"reaction:{ident}"


async def undo_feedback(taste: Taste, owner: str, token: str) -> bool:
    """Undo one active choice for this account. Stale and repeated forms do nothing."""
    kind, _, value = token.partition(":")
    if not value.isdecimal() or len(value) > 19 or int(value) >= 2**63:
        return False
    if kind == "snooze":
        return await taste.steering.unsnooze(owner, int(value))
    if kind == "reaction":
        return (
            await taste.steering.undo(owner, int(value), source="dashboard", reaction_only=True)
            is not None
        )
    return False


async def names(taste: Taste, owner: str) -> list[dict[str, Any]]:
    """One-star ratings are edited in the music app. Other hides have a local Undo."""
    return [
        dict(row)
        for row in await taste.store.fetchall(
            "SELECT r.kind,r.item_id, r.first_seen <= COALESCE(p.ratings_first,-1) AS earlier,"
            " CASE r.kind"
            " WHEN 'album' THEN (SELECT album||' · '||artist FROM collection_tracks"
            " WHERE library_id=? AND album_id=r.item_id AND present=1 LIMIT 1)"
            " WHEN 'artist' THEN COALESCE((SELECT name FROM taste_artists a WHERE"
            " a.owner_id=r.owner_id AND a.artist_id=r.item_id),"
            " (SELECT artist FROM collection_tracks"
            " WHERE library_id=? AND artist_id=r.item_id AND present=1 LIMIT 1)) END AS name"
            " FROM taste_ratings r LEFT JOIN taste_profiles p ON p.owner_id=r.owner_id"
            " WHERE r.owner_id=? AND r.rating=1 ORDER BY r.first_seen DESC, r.kind, r.item_id",
            [taste.profiles.library_id] * 2 + [owner],
        )
    ]


async def favorites(taste: Taste, owner: str, offset: int) -> dict[str, Any]:
    steering = taste.steering
    settings = await steering.settings(owner)
    entries = await steering.entries(owner)
    effective = await steering.levels(owner)
    artists = [(a, v) for a, v in await taste.profiles.steered(owner, levels=effective) if v > 0]
    levels = {
        e.item_id: e for e in entries if e.kind == "artist" and e.action in ("boost", "turn_off")
    }
    for alias, native in effective.aliases.items():
        if native and alias in levels:
            levels.setdefault(native, levels[alias])
    tags = {e.item_id: e for e in entries if e.kind == "genre"}
    skips = (
        []
        if settings.stop_learning
        else await taste.store.fetchall(
            "SELECT s.app, s.started_at, s.listened, s.song_id FROM taste_skips s"
            " WHERE s.owner_id=? AND s.undone=0 AND s.kind='definite'"
            " AND s.song_id NOT IN (SELECT value FROM json_each(?))"
            " ORDER BY s.started_at DESC LIMIT 10",
            [
                owner,
                json.dumps(sorted((await taste.exclusions.current(owner)).songs)),
            ],
        )
    )
    earlier = await names(taste, owner)
    snoozes = await steering.snoozes(owner)
    songs = {s["song_id"] for s in skips}
    songs.update(e.item_id for e in entries if e.kind == "song")
    songs.update(r["item_id"] for r in earlier if r["kind"] == "song")
    songs.update(s["item_id"] for s in snoozes)
    agents: dict[str, list[dict[str, Any]]] = {}
    for change in await steering.agent_history(owner):
        agents.setdefault(change["agent_id"], []).append(change)
        if change["kind"] == "song":
            songs.add(change["item_id"])
    # Keep catalog snapshots for songs which never entered the library. All other
    # previews come from this library's index in one read, never from display labels.
    previews: dict[str, Any] = {e.item_id: e.track for e in entries if e.track}
    previews.update({s["item_id"]: s["track"] for s in snoozes if s["track"]})
    missing = songs - previews.keys()
    if missing:
        links = await library.song_links(
            taste.store.fetchall, (s for s in missing if s.startswith("sh.tr."))
        )
        indexed = await taste.store.fetchall(
            "SELECT song_id AS id, title, artist, album FROM collection_tracks"
            " WHERE library_id=? AND present=1 AND song_id IN (SELECT value FROM json_each(?))",
            [taste.profiles.library_id, json.dumps(sorted({links.get(s, s) for s in missing}))],
        )
        tracks = {r["id"]: dict(r) for r in indexed}
        for song in missing:
            if track := tracks.get(links.get(song, song)):
                previews[song] = track
    return {
        "settings": settings,
        "ratings": await steering.ratings(owner),
        "earlier": earlier,
        "previews": previews,
        "artists": artists[offset : offset + ARTISTS_PER_PAGE],
        "count": len(artists),
        "highest": artists[0][1] if artists else 1,
        "previous": max(0, offset - ARTISTS_PER_PAGE) if offset else None,
        "following": offset + ARTISTS_PER_PAGE
        if offset + ARTISTS_PER_PAGE < len(artists)
        else None,
        "levels": levels,
        "tags": tags,
        "genres": [(name, tags.get(fold(name))) for name, _ in await genres(taste, owner)],
        "skips": skips,
        "agents": agents,
        "choices": [
            e for e in entries if e.action in ("love", "boost", "turn_off") and not e.agent_id
        ],
        "hidden": [e for e in entries if e.action in ("hide", "not_for_me")],
        "snoozes": snoozes,
    }


class Pages:
    def __init__(self, playlists: Playlists) -> None:
        self.playlists = playlists
        self.dashboard = playlists.dashboard
        self.batches: dict[str, Batch] = {}

    def routes(self) -> list[Route]:
        page = self.dashboard._personal_page
        return [
            Route("/discovery", page(self.mixes), methods=["GET"]),
            Route("/discovery/settings", page(self.settings), methods=["GET", "POST"]),
            Route("/discovery/taste", page(self.taste_page), methods=["GET"]),
            Route("/discovery/steer", page(self.steer), methods=["POST"]),
            Route("/discovery/tune", page(self.tune), methods=["GET", "POST"]),
            Route(
                "/discovery/tune/{batch}/{index:int}",
                self.dashboard._personal_api(self.audio),
                methods=["GET"],
            ),
        ]

    @property
    def taste(self) -> Taste | None:
        services = self.dashboard.services
        return services.taste if services is not None else None

    async def mixes(self, request: Request, session: Session) -> Response:
        from shijhon.dashboard import picker

        return await self.playlists.render(
            session, discovery="mixes", prefill=picker.prefill(request.query_params)
        )

    async def settings(self, request: Request, session: Session) -> Response:
        error = ""
        if self.taste and request.method == "POST":
            form, owner = request.state.form, session.user_id
            steering = self.taste.steering
            try:
                if not all(
                    form.get(key) in ("true", "false") for key in ("ratings", "stop_learning")
                ):
                    raise ValueError
                async with self.playlists.service.changes:
                    old = await steering.settings(owner)
                    if old.new_music != form["new_music"]:
                        await self.playlists.service.check_new_music(owner, form["new_music"])
                    await steering.set_preferences(
                        owner,
                        stop_learning=form["stop_learning"] == "true",
                        new_music=form["new_music"],
                        mix_percent=int(form["mix_percent"]),
                        prompt_percent=int(form["prompt_percent"]),
                        agent_percent=int(form["agent_percent"]),
                    )
                    if old.rating_steering != (form["ratings"] == "true"):
                        await steering.set_rating_steering(
                            owner, not old.rating_steering, source="dashboard"
                        )
                    if old.new_music != form["new_music"]:
                        self.playlists.service.notify()
                self.dashboard._remember(
                    session, Flash(page="settings", words="Discovery settings saved.")
                )
                return self.dashboard._see("/discovery/settings")
            except PlaylistError as exc:
                error = str(exc)
            except (KeyError, ValueError):
                error = "Enter a whole percentage from 1 to 100 for each playlist type."
        return await self.playlists.render(session, discovery="settings", error=error)

    async def taste_page(self, request: Request, session: Session) -> Response:
        start = request.query_params.get("offset", "0")[:7]
        offset = int(start) if start.isdecimal() else 0
        data = await favorites(self.taste, session.user_id, offset) if self.taste else {}
        return await self.dashboard._render(
            "taste.html",
            session=session,
            current="discovery",
            ready=bool(data),
            notice=self.dashboard._flash_for(session, "taste"),
            **data,
        )

    async def steer(self, request: Request, session: Session) -> Response:
        form, owner = request.state.form, session.user_id
        if not self.taste:
            return Response(status_code=503, headers=HEADERS)
        steering = self.taste.steering
        target = "settings" if form.get("kind") == "genre" else "taste"
        try:
            action = form.get("action", "")
            if action == "earlier":
                await steering.set_earlier_ratings(
                    owner, form["value"] == "true", source="dashboard"
                )
            elif action == "undo":
                entry = int(form["entry"])
                # Pressing an active Boost or Less is also an Undo. An agent's
                # change can have replaced a personal choice that should return.
                choice = await self.taste.store.fetchone(
                    "SELECT c.id,c.agent_id FROM taste_agent_changes c"
                    " JOIN taste_steering s ON c.owner_id=s.owner_id AND c.agent_id=s.agent_id"
                    " AND c.kind=s.kind AND c.item_id=s.item_id AND c.target='level'"
                    " WHERE s.owner_id=? AND s.id=? AND s.undone_at IS NULL"
                    " AND s.action IN ('boost','turn_off')",
                    [owner, entry],
                )
                if choice:
                    await steering.undo_agent(owner, choice["agent_id"], undo_id=choice["id"])
                else:
                    await steering.undo(owner, entry, source="dashboard")
            elif action == "unsnooze":
                await steering.unsnooze(owner, int(form["entry"]))
            elif action == "undo_skip":
                await steering.undo_skip(owner, form["app"], float(form["started"]))
            elif action == "undo_agent":
                await steering.undo_agent(
                    owner,
                    form["agent"],
                    undo_id=int(form["change"]) if form.get("change") else None,
                )
            elif action in ("boost", "turn_off", "hide") and form.get("kind") in (
                "artist",
                "genre",
            ):
                name = form["name"].strip()
                item = name if form["kind"] == "genre" else form["item"]
                if not name or not is_text(name) or not is_text(item):
                    raise ValueError
                await steering.steer(
                    owner, action, form["kind"], item, source="dashboard", name=name
                )
            else:
                raise ValueError
        except (ValueError, KeyError, OverflowError):
            self.dashboard._remember(
                session, Flash(page=target, words="Choose the item again.", tone="error")
            )
        return self.dashboard._see(
            f"/discovery/{target}" + ("#genres" if target == "settings" else "")
        )

    def batch(self, key: str, session: Session) -> Batch | None:
        batch = self.batches.get(key)
        if not batch or batch.session != session.token_hash or time.monotonic() > batch.expires:
            return None
        return batch

    async def tune(self, request: Request, session: Session) -> Response:
        from shijhon.playlists.discovery import suggestions

        owner = session.user_id
        taste = self.taste
        if not taste:
            return Response(status_code=503, headers=HEADERS)
        form = request.state.form if request.method == "POST" else request.query_params
        key = form.get("batch", "")
        batch = self.batch(key, session)
        error = ""
        try:
            if request.method == "POST":
                if form.get("action") == "start":
                    current = (await taste.steering.levels(owner)).genres
                    connection = await self.playlists.owned_connection(session)
                    for i, genre in enumerate(GENRES):
                        if form.get(f"pick_{i}") == "true" and current.get(fold(genre), 1) <= 1:
                            await taste.steering.steer(
                                owner, "boost", "genre", genre, source="dashboard", name=genre
                            )
                    tracks = await suggestions(
                        self.playlists.service, connection, BATCH_SIZE, playable=True
                    )
                    key = secrets.token_hex(16)
                    while len(self.batches) >= BATCHES:
                        old_key = next(iter(self.batches))
                        self.batches.pop(old_key)
                    self.batches[key] = Batch(
                        session.token_hash, time.monotonic() + BATCH_SECONDS, tracks
                    )
                elif batch:
                    async with batch.lock:
                        if (
                            form.get("index") != str(batch.index)
                            or form.get("revision") != str(batch.revision)
                            or self.batch(key, session) is not batch
                        ):
                            raise PlaylistError("That card has changed. Check the current song.")
                        action = form.get("action", "")
                        if action == "undo" and batch.last and batch.last[1]:
                            choice = batch.last[1]
                            batch.last = None
                            if choice != "skip" and not await undo_feedback(taste, owner, choice):
                                raise SteeringError("That choice has already changed.")
                            batch.index -= 1
                        elif batch.index < len(batch.tracks) and action in (
                            "love",
                            "not_for_me",
                            "skip",
                        ):
                            track = batch.tracks[batch.index]
                            batch.last = (
                                (f"Skipped “{track.title}”.", "skip")
                                if action == "skip"
                                else await song_feedback(taste, owner, track, action)
                            )
                            batch.index += 1
                        else:
                            raise SteeringError("Choose a reaction.")
                        batch.revision += 1
                        batch.expires = time.monotonic() + BATCH_SECONDS
                else:
                    raise PlaylistError("That card has changed. Start another set.")
                return self.dashboard._see(f"/discovery/tune?batch={key}")
            if key and batch is None:
                error = "That set has expired. Start another one."
        except (PlaylistError, SteeringError) as exc:
            error = str(exc)
        levels = (await taste.steering.levels(owner)).genres
        return await self.dashboard._render(
            "tune.html",
            session=session,
            current="discovery",
            genres=GENRES,
            batch=batch,
            key=key,
            error=error,
            chosen={genre for genre in GENRES if levels.get(fold(genre), 1) > 1},
        )

    async def audio(self, request: Request, session: Session) -> Response:
        key = request.path_params["batch"]
        index = request.path_params["index"]
        batch = self.batch(key, session)
        if not batch or index >= len(batch.tracks) or index != batch.index:
            return Response(status_code=404, headers=HEADERS)
        try:
            connection = await self.playlists.owned_connection(session)
            track = batch.tracks[index]
            song = track.id
            if not song.startswith("sh.tr."):
                await self.playlists.service.native_track(connection, song, library_bound=False)

            def current() -> bool:
                return self.batch(key, session) is batch and index == batch.index

            if not current():
                return Response(status_code=404, headers=HEADERS)
            # Allow time to hear this song before the next reaction or seek.
            if request.method == "GET":
                batch.expires = time.monotonic() + BATCH_SECONDS + track.duration
            return SongAudio(self.dashboard, connection, song, current=current)
        except PlaylistError:
            return Response(status_code=403, headers=HEADERS)

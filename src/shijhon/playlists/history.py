"""Bounded Last.fm history imports and similarity evidence, with no audio/catalog role."""

from __future__ import annotations

import logging
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import Any

import anyio
import anyio.lowlevel
import httpx
from aiolimiter import AsyncLimiter

from shijhon.config import PlaylistSettings
from shijhon.playlists.listenbrainz import ListenBrainz, ListeningUnavailable, Similar
from shijhon.playlists.model import Connection, PlaylistError, music_key
from shijhon.playlists.repository import AI_FIELDS
from shijhon.store import Store

log = logging.getLogger(__name__)

ENDPOINT = "https://ws.audioscrobbler.com/2.0/"
SEEDS = 12  # the history's songs whose similar songs a discovery mix is chosen from
SIMILAR_PER_SEED = 30
LISTENING_SECONDS = 30.0  # ListenBrainz's similar songs for discovery, at most
LISTENING_GRACE = 10.0  # ... and once Last.fm's are all there


def items(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, dict):
        return [value]
    return [x for x in value if isinstance(x, dict)] if isinstance(value, list) else []


def text(value: Any) -> str:
    if isinstance(value, dict):
        return str(value.get("#text") or value.get("name") or "")[:300]
    return str(value or "")[:300]


class History:
    def __init__(self, store: Store, settings: PlaylistSettings) -> None:
        self.store, self.settings = store, settings
        self.http = httpx.AsyncClient(timeout=20, trust_env=False)
        self.pace = AsyncLimiter(2, 1)
        # ListenBrainz's songs listened together, next to Last.fm's similar songs (set by
        # the app; None: not asked).
        self.listenbrainz: ListenBrainz | None = None

    async def aclose(self) -> None:
        await self.http.aclose()

    async def ask(
        self,
        connection: Connection,
        method: str,
        *,
        authorize: Callable[[], Awaitable[None]] | None = None,
        **params: Any,
    ) -> dict[str, Any]:
        async with self.pace:
            if authorize:
                await authorize()
            try:
                async with self.http.stream(
                    "GET",
                    ENDPOINT,
                    params={
                        "api_key": connection.history_key.get_secret_value(),
                        "method": method,
                        "format": "json",
                        **params,
                    },
                ) as response:
                    body = bytearray()
                    async for part in response.aiter_bytes():
                        body.extend(part)
                        if len(body) > 2_000_000:
                            raise ValueError
                    import json

                    data = json.loads(body)
                    if (
                        response.status_code != 200
                        or not isinstance(data, dict)
                        or data.get("error")
                    ):
                        raise ValueError
                    return data
            except (httpx.HTTPError, ValueError):
                raise PlaylistError(
                    "Last.fm did not return usable data. Check the profile and API key."
                ) from None

    async def sync(
        self,
        connection: Connection,
        *,
        authorize: Callable[[], Awaitable[None]] | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        if authorize:
            await authorize()
        connection.require_history()
        row = await self.store.fetchone(
            "SELECT * FROM playlist_owners WHERE id=?", [connection.user_id]
        )
        assert row is not None
        # Shared model settings are merged for callers, not stored in this profile, and
        # fresh native credentials from a sign-in are no change (``same_settings``).
        stored = Connection.model_validate_json(row["connection"])
        unshared = {*AI_FIELDS, "token", "salt", "epoch"}
        if stored.model_dump(exclude=unshared) != connection.model_dump(exclude=unshared):
            raise PlaylistError("The history connection changed during import. Generate again.")
        until = int(time.time()) - 1  # fixed ceiling: pagination cannot chase new scrobbles
        first = int(row["history_from"]) or until - self.settings.history_days * 86400
        start = max(first, int(row["history_until"]) - 7 * 86400)
        pending: list[tuple[Any, ...]] = []
        total_pages: int | None = None
        total_count: int | None = None
        page_size: int | None = None
        seen: set[tuple[Any, ...]] = set()
        returned = 0
        params: dict[str, Any] = {"from": start, "to": until}
        if authorize:
            params["authorize"] = authorize
        for page in range(1, self.settings.history_pages + 1):
            data = await self.ask(
                connection,
                "user.getRecentTracks",
                user=connection.history_user,
                limit=200,
                page=page,
                **params,
            )
            recent = data.get("recenttracks")
            if not isinstance(recent, dict):
                raise PlaylistError("Last.fm returned an incomplete listening-history page.")
            try:
                if "track" not in recent or not isinstance(recent["track"], (list, dict)):
                    raise ValueError
                attrs = recent["@attr"]
                declared_pages = int(attrs["totalPages"])
                pages = max(1, declared_pages)
                count = int(attrs["total"])
                per_page = int(attrs["perPage"])
                if (
                    int(attrs["page"]) != page
                    or declared_pages < 0
                    or count < 0
                    or not 1 <= per_page <= 200
                    or pages != max(1, (count + per_page - 1) // per_page)
                    or (page_size is not None and page_size != per_page)
                    or (total_count is not None and total_count != count)
                ):
                    raise ValueError
                page_size, total_count = per_page, count
                if total_pages is not None and total_pages != pages:
                    raise ValueError
                total_pages = pages
                if pages > 1 and not items(recent["track"]):
                    raise ValueError
                raw = recent["track"] if isinstance(recent["track"], list) else [recent["track"]]
                if any(not isinstance(item, dict) for item in raw):
                    raise ValueError
                played = sum(s.get("@attr", {}).get("nowplaying") != "true" for s in raw)
                if played != min(per_page, max(0, count - (page - 1) * per_page)):
                    raise ValueError
                returned += played
                for song in items(recent.get("track", [])):
                    if song.get("@attr", {}).get("nowplaying") == "true":
                        continue
                    at = int(song["date"]["uts"])
                    artist, title = text(song.get("artist")), text(song.get("name"))
                    if not artist or not title or not start <= at <= until:
                        raise ValueError
                    listen = (connection.user_id, at, artist, title, text(song.get("album")))
                    if listen in seen:
                        raise ValueError
                    seen.add(listen)
                    pending.append(listen)
            except (ValueError, KeyError, TypeError):
                raise PlaylistError(
                    "History changed during import or contains incomplete data. Retry the run."
                ) from None
            if page >= pages:
                break
        else:
            raise PlaylistError(
                "History exceeds this installation's page limit. Increase playlists.history_pages."
            )
        if total_count is not None and returned != total_count:
            raise PlaylistError("Last.fm returned an incomplete history import. Retry the run.")
        if authorize:
            await authorize()
        # Only a complete import advances the cursor. An overlap catches delayed scrobbles.
        async with self.store.transaction() as db:
            cursor = await db.execute(
                "SELECT connection,generation FROM playlist_owners WHERE id=?", [connection.user_id]
            )
            current = await cursor.fetchone()
            if (
                not current
                or not stored.same_settings(Connection.model_validate_json(current["connection"]))
                or current["generation"] != row["generation"]
            ):
                raise PlaylistError("The history connection changed during import. Generate again.")
            await db.executemany(
                "INSERT OR IGNORE INTO playlist_listens VALUES (?,?,?,?,?)", pending
            )
            await db.execute(
                "UPDATE playlist_owners SET history_until=?,history_from=? WHERE id=?",
                [until, first, connection.user_id],
            )
        if authorize:
            await authorize()
        rows = await self.store.fetchall(
            "SELECT at,artist,title,album FROM playlist_listens WHERE owner=? ORDER BY at DESC",
            [connection.user_id],
        )
        return [dict(r) for r in rows], first

    async def candidates(
        self, connection: Connection, listens: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """The songs similar to the history's most played recent songs, by Last.fm and by
        ListenBrainz (asked at the same time; a song both list scores for both), then its
        familiar songs. ListenBrainz is optional: it is waited for at most
        ``LISTENING_GRACE`` seconds after Last.fm's last answer, and its failure is no
        failure of the run."""
        if not listens:
            raise PlaylistError("The imported listening history is empty.")
        now = time.time()
        weights: Counter[str] = Counter()
        examples: dict[str, dict[str, Any]] = {}
        for listen in listens:
            key = music_key(listen["artist"], listen["title"])
            weights[key] += 1 / (1 + max(0, now - listen["at"]) / (30 * 86400))
            examples.setdefault(key, listen)
        seeds = [(examples[key], weight) for key, weight in weights.most_common(SEEDS)]
        pool: dict[str, dict[str, Any]] = {}
        listened: dict[int, Similar] = {}
        heard = anyio.Event()

        async def ask_listenbrainz() -> None:
            try:
                if self.listenbrainz is not None and self.listenbrainz.on:
                    with anyio.move_on_after(LISTENING_SECONDS):
                        songs = [(seed["artist"], seed["title"]) for seed, _ in seeds]
                        await self.listenbrainz.similar_to_many(songs, listened)
            except ListeningUnavailable:
                pass
            except Exception as exc:  # optional: never the run's failure
                log.warning("listenbrainz: discovery candidates failed: %s", type(exc).__name__)
            finally:
                heard.set()

        failure: PlaylistError | None = None
        async with anyio.create_task_group() as group:
            group.start_soon(ask_listenbrainz)
            try:
                for seed, weight in seeds:
                    await self._similar(connection, seed, weight, pool)
                with anyio.move_on_after(LISTENING_GRACE):
                    await heard.wait()
            except PlaylistError as exc:
                failure = exc
            group.cancel_scope.cancel()
        if failure is not None:
            raise failure
        for at, similar in sorted(listened.items()):
            weight = seeds[at][1]
            for artist, title, score in similar[:SIMILAR_PER_SEED]:
                entry = pool.setdefault(
                    music_key(artist, title),
                    {
                        "artist": artist,
                        "title": title,
                        "album": "",
                        "duration": 0,
                        "score": 0.0,
                        "reason": "Listened together with tracks in your imported history",
                        "lastfm": False,  # (Last.fm may not know it)
                    },
                )
                entry["score"] += min(1.0, max(0.0, score)) * weight
        # Familiar older songs can supply the requested familiar share too.
        for key, weight in weights.most_common(100):
            seed = examples[key]
            pool.setdefault(
                key,
                {
                    "artist": seed["artist"],
                    "title": seed["title"],
                    "album": seed["album"],
                    "duration": 0,
                    "score": weight * 0.1,
                    "reason": "A familiar track from your imported history",
                },
            )
        return sorted(pool.values(), key=lambda x: -x["score"])[: self.settings.candidate_limit]

    async def _similar(
        self,
        connection: Connection,
        seed: dict[str, Any],
        weight: float,
        pool: dict[str, dict[str, Any]],
    ) -> None:
        """Last.fm's similar songs of one seed, into the pool."""
        data = await self.ask(
            connection,
            "track.getSimilar",
            artist=seed["artist"],
            track=seed["title"],
            limit=SIMILAR_PER_SEED,
            autocorrect=0,
        )
        similar = data.get("similartracks")
        if not isinstance(similar, dict):
            raise PlaylistError("Last.fm returned incomplete similarity data.")
        for song in items(similar.get("track", [])):
            artist, title = text(song.get("artist")), text(song.get("name"))
            if not artist or not title:
                continue
            candidate = music_key(artist, title)
            try:
                score = min(1, max(0, float(song.get("match", 0)))) * weight
            except (ValueError, TypeError):
                continue
            entry = pool.setdefault(
                candidate,
                {
                    "artist": artist,
                    "title": title,
                    "album": "",
                    "duration": 0,
                    "score": 0.0,
                    "reason": "Similar to tracks in your imported history",
                },
            )
            entry["score"] += score
        await anyio.lowlevel.checkpoint()

    async def info(self, connection: Connection, song: dict[str, Any]) -> dict[str, Any]:
        data = await self.ask(
            connection, "track.getInfo", artist=song["artist"], track=song["title"], autocorrect=0
        )
        track = data.get("track", {})
        if not isinstance(track, dict):
            return song
        try:
            duration = max(0, int(track.get("duration") or 0) // 1000)
        except (ValueError, TypeError):
            duration = 0
        album = track.get("album", {})
        return {
            **song,
            "duration": duration,
            "album": text(album.get("title")) if isinstance(album, dict) else song["album"],
        }

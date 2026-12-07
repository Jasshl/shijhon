"""An account's listening history and the songs similar to it, for discovery mixes, from the
sources the account chose on the Playlists page (no audio or catalog role):

- history: Navidrome's own plays (``navidrome.py``; read as they are), or the listens of a
  Last.fm or ListenBrainz user, imported in bounded pages (each import adds what is new);
- similar songs: Last.fm (with ListenBrainz beside it), ListenBrainz, or Navidrome's own,
  which also stands in for the seeds ListenBrainz gives none for.

Last.fm answers its read methods only to keys whose account has Last.fm Pro: a refusal
(error 33) is remembered per key (``RefusedKeys``)."""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import Any

import anyio
import anyio.lowlevel
import httpx
from aiolimiter import AsyncLimiter
from pydantic import SecretStr

from shijhon.config import PlaylistSettings
from shijhon.playlists.client import OwnerClient
from shijhon.playlists.listenbrainz import (
    ListenBrainz,
    ListeningUnavailable,
    ListensRefused,
    Similar,
)
from shijhon.playlists.model import Connection, PlaylistError, music_key
from shijhon.playlists.navidrome import NavidromeOwn
from shijhon.playlists.repository import AI_FIELDS
from shijhon.store import Store

log = logging.getLogger(__name__)

ENDPOINT = "https://ws.audioscrobbler.com/2.0/"
SEEDS = 12  # the history's songs whose similar songs a discovery mix is chosen from
SIMILAR_PER_SEED = 30
LISTENING_SECONDS = 30.0  # ListenBrainz's similar songs for discovery, at most
LISTENING_GRACE = 10.0  # ... and once Last.fm's are all there


REFUSED = 33  # Last.fm's error for a key whose account does not have Last.fm Pro
REFUSAL_SECONDS = 86400.0  # a refused key is not asked again for this long
HISTORY_REFUSED = (
    "Last.fm gives listening history only to keys whose account has Last.fm Pro."
    " This key's account does not."
)
CHECK_SECONDS = 5.0
NAVIDROME_SECONDS = 10.0  # Navidrome's similar songs of one seed, its search included
LISTENBRAINZ_OFF = (
    "ListenBrainz is turned off on this server. Choose another source of listening history."
)


def is_refusal(data: Any) -> bool:
    """Whether Last.fm's answer says the key is refused (HTTP 403 with error 33): its
    account lacks Last.fm Pro. That is no outage; the answer will stay the same."""
    return isinstance(data, dict) and data.get("error") in (REFUSED, str(REFUSED))


class RefusedKeys:
    """The Last.fm keys Last.fm refused, for a day (in memory; never the keys themselves,
    only a fingerprint)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self._until: dict[str, float] = {}
        self._accepted: set[str] = set()  # ... and those it accepted when asked

    @staticmethod
    def _id(key: SecretStr | str) -> str:
        value = key.get_secret_value() if isinstance(key, SecretStr) else key
        return hashlib.sha256(value.encode()).hexdigest()[:16]

    def refused(self, key: SecretStr | str) -> bool:
        until = self._until.get(self._id(key))
        return until is not None and self.clock() < until

    def refuse(self, key: SecretStr | str) -> None:
        """Remember the refusal; logged once while it is remembered."""
        if not self.refused(key):
            log.warning("lastfm: a key was refused; its account needs Last.fm Pro")
        self._until[self._id(key)] = self.clock() + REFUSAL_SECONDS

    def forget(self, key: SecretStr | str) -> None:
        self._until.pop(self._id(key), None)
        self._accepted.discard(self._id(key))

    def accept(self, key: SecretStr | str) -> None:
        self._accepted.add(self._id(key))

    def known(self, key: SecretStr | str) -> bool:
        """Whether Last.fm was asked about this key: it refuses it, or it accepted it."""
        return self.refused(key) or self._id(key) in self._accepted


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
        self.refusals = RefusedKeys()  # the keys Last.fm refused (see ``is_refusal``)
        # ListenBrainz's songs listened together, next to Last.fm's similar songs (set by
        # the app; None: not asked).
        self.listenbrainz: ListenBrainz | None = None
        self.client: OwnerClient | None = None  # Navidrome as the account (set by Playlists)

    def own(self) -> NavidromeOwn:
        """Navidrome's own plays and similar songs, read as the account."""
        if self.client is None:
            raise PlaylistError("Playlist services are starting.")
        return NavidromeOwn(self.client)

    async def aclose(self) -> None:
        await self.http.aclose()

    async def check_key(self, key: SecretStr) -> bool | None:
        """Ask Last.fm once whether it accepts this key (one similar-songs request): False
        when it refuses it (remembered), True when it answers with similar songs (a refusal
        remembered before is forgotten), None when that could not be told (an outage, a
        timeout, another error), which changes nothing remembered."""
        try:
            with anyio.fail_after(CHECK_SECONDS):
                async with self.pace:
                    response = await self.http.get(
                        ENDPOINT,
                        params={
                            "api_key": key.get_secret_value(),
                            "method": "track.getSimilar",
                            "format": "json",
                            "artist": "Cher",
                            "track": "Believe",
                            "limit": "1",
                        },
                    )
            data = response.json()
        except (httpx.HTTPError, ValueError, TimeoutError):
            return None
        if is_refusal(data):
            self.refusals.refuse(key)
            return False
        if (
            response.status_code != 200
            or not isinstance(data, dict)
            or data.get("error")
            or "similartracks" not in data
        ):
            return None
        self.refusals.forget(key)
        self.refusals.accept(key)
        return True

    async def recheck(self, connection: Connection) -> None:
        """Ask Last.fm about the account's key when a source it chose is Last.fm and the
        key is refused or was not asked about yet (``check_key``)."""
        key = connection.lastfm_key
        chosen = (connection.listens_source, connection.similar_source, connection.tags_source)
        if (
            key is not None
            and "lastfm" in chosen
            and (self.refusals.refused(key) or not self.refusals.known(key))
        ):
            await self.check_key(key)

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
                    data = json.loads(body)
                    if is_refusal(data):
                        self.refusals.refuse(connection.history_key)
                        raise PlaylistError(HISTORY_REFUSED)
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
        """The account's listening history from its chosen source, the newest first, and
        when it begins. Last.fm's and ListenBrainz's listens are imported (each import
        adds what is new); Navidrome's plays are read as they are, never saved."""
        if authorize:
            await authorize()
        connection.require_history()
        if connection.listens_source == "navidrome":
            first = int(time.time()) - self.settings.history_days * 86400
            listens = await self.own().plays(connection, first, authorize=authorize)
            return listens, first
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
        until = int(time.time()) - 1  # fixed ceiling: pagination cannot chase new listens
        first = int(row["history_from"]) or until - self.settings.history_days * 86400
        start = max(first, int(row["history_until"]) - 7 * 86400)
        if connection.listens_source == "listenbrainz":
            pending = await self._listenbrainz_listens(connection, start, until)
        else:
            pending = await self._lastfm_listens(connection, start, until, authorize)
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

    async def _listenbrainz_listens(
        self, connection: Connection, start: int, until: int
    ) -> list[tuple[Any, ...]]:
        """The account's ListenBrainz listens from ``start`` to ``until``: its public
        listens, a page at a time from the newest, at ListenBrainz's pace."""
        listening = self.listenbrainz
        if listening is None or not listening.on:
            raise PlaylistError(LISTENBRAINZ_OFF)
        pending: list[tuple[Any, ...]] = []
        seen: set[tuple[Any, ...]] = set()
        before = until + 1
        for _ in range(self.settings.history_pages):
            try:
                page, more = await listening.listens(connection.listenbrainz_user, before)
            except ListensRefused:
                raise PlaylistError(
                    "ListenBrainz knows no user of that name. Check the ListenBrainz username."
                ) from None
            except ListeningUnavailable:
                raise PlaylistError("ListenBrainz did not answer. Try again later.") from None
            for at, artist, title, album in page:
                listen = (connection.user_id, at, artist, title, album)
                if start <= at <= until and listen not in seen:
                    seen.add(listen)
                    pending.append(listen)
            oldest = min((at for at, *_ in page), default=start - 1)
            if not more or oldest < start:
                return pending
            # (The oldest second again: listens of one second may span two pages.)
            before = oldest + 1 if oldest + 1 < before else oldest
        raise PlaylistError(
            "History exceeds this installation's page limit. Increase playlists.history_pages."
        )

    async def _lastfm_listens(
        self,
        connection: Connection,
        start: int,
        until: int,
        authorize: Callable[[], Awaitable[None]] | None,
    ) -> list[tuple[Any, ...]]:
        """The account's Last.fm scrobbles from ``start`` to ``until``, checked complete."""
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
        return pending

    def lastfm_key(self, connection: Connection) -> SecretStr | None:
        """The key Last.fm is asked with for similar songs: the account's, when similar
        songs come from Last.fm and Last.fm does not refuse it."""
        key = connection.lastfm_key
        if connection.similar_source != "lastfm" or key is None or self.refusals.refused(key):
            return None
        return key

    async def candidates(
        self, connection: Connection, listens: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """The songs similar to the history's most played recent songs, then its familiar
        songs. From the account's source of similar songs: Last.fm (with ListenBrainz, asked
        at the same time; a song both list scores for both), ListenBrainz, or Navidrome's
        own. A key Last.fm refuses counts as ListenBrainz chosen. ListenBrainz is optional:
        it is waited for at most ``LISTENING_SECONDS`` (``LISTENING_GRACE`` after Last.fm's
        last answer), and its failure is no failure of the run; the seeds it gave none for
        get Navidrome's own instead."""
        if not listens:
            raise PlaylistError("The imported listening history is empty.")
        now = time.time()
        weights: Counter[str] = Counter()
        examples: dict[str, dict[str, Any]] = {}
        for listen in listens:
            key = music_key(listen["artist"], listen["title"])
            age = max(0, now - listen["at"]) / (30 * 86400)
            weights[key] += listen.get("plays", 1) / (1 + age)
            examples.setdefault(key, listen)
        seeds = [(examples[key], weight) for key, weight in weights.most_common(SEEDS)]
        pool: dict[str, dict[str, Any]] = {}
        listened: dict[int, Similar] = {}
        heard = anyio.Event()
        lastfm = self.lastfm_key(connection)
        source = (
            "lastfm"
            if lastfm is not None
            else "navidrome"
            if connection.similar_source == "navidrome"
            else "listenbrainz"
        )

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
        if source != "navidrome":
            async with anyio.create_task_group() as group:
                group.start_soon(ask_listenbrainz)
                try:
                    if lastfm is not None:
                        for seed, weight in seeds:
                            await self._similar(connection, seed, weight, pool)
                        with anyio.move_on_after(LISTENING_GRACE):
                            await heard.wait()
                except PlaylistError as exc:
                    if lastfm is None or not self.refusals.refused(lastfm):
                        failure = exc
                    source = "listenbrainz"  # (refused meanwhile: as without a key)
                if failure is None and source == "listenbrainz":
                    await heard.wait()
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
                        "reason": "Listened together with tracks in your listening history",
                        "lastfm": False,  # (Last.fm may not know it)
                    },
                )
                entry["score"] += min(1.0, max(0.0, score)) * weight
        if source != "lastfm":
            # Navidrome's own similar songs: of every seed when chosen, else of the seeds
            # ListenBrainz gave none for.
            await self._navidrome_similar(
                connection,
                [(seed, weight) for at, (seed, weight) in enumerate(seeds) if at not in listened],
                pool,
            )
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
                    "reason": "A familiar track from your listening history",
                    "lastfm": False,
                },
            )
        return sorted(pool.values(), key=lambda x: -x["score"])[: self.settings.candidate_limit]

    async def _navidrome_similar(
        self,
        connection: Connection,
        seeds: list[tuple[dict[str, Any], float]],
        pool: dict[str, dict[str, Any]],
    ) -> None:
        """Navidrome's own similar songs of these seeds, into the pool (a seed the library
        lacks has none). Optional: Navidrome failing leaves the pool as it is."""
        for seed, weight in seeds:
            try:
                with anyio.fail_after(NAVIDROME_SECONDS):
                    songs = await self.own().similar(
                        connection,
                        seed["artist"],
                        seed["title"],
                        SIMILAR_PER_SEED,
                        str(seed.get("id") or ""),
                    )
            except (PlaylistError, TimeoutError):
                log.info("discovery: Navidrome's similar songs unavailable")
                return
            for rank, song in enumerate(songs):
                entry = pool.setdefault(
                    music_key(song["artist"], song["title"]),
                    {
                        "artist": song["artist"],
                        "title": song["title"],
                        "album": song["album"],
                        "duration": song["duration"],
                        "score": 0.0,
                        "reason": "Similar to tracks in your listening history",
                        "lastfm": False,
                    },
                )
                entry["score"] += (1 - rank / max(1, len(songs))) * weight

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
                    "reason": "Similar to tracks in your listening history",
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

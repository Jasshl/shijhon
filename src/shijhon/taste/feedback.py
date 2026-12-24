"""Outcomes of published playlists, read only for their owner.

Feedback describes the latest publication and the owner's edits in Navidrome. Source
learning uses the retained publications locally, without reading any native playlist
or asking the catalog. A radio answer or an unpublished suggestion teaches it nothing.
"""

from __future__ import annotations

import json
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import aiosqlite

from shijhon.matching.normalize import artist_names
from shijhon.playlists.changes import Changes
from shijhon.playlists.model import Connection, ErrorAnswer, PlaylistError, Track, music_key
from shijhon.playlists.navidrome import played_at
from shijhon.playlists.resolve import same_recording
from shijhon.taste import library
from shijhon.taste.account import dicts, people
from shijhon.taste.tuning import (
    DAY,
    EXPOSURES_KEEP_DAYS,
    IGNORED_DAYS,
    NOW_PLAYING_KEEP_DAYS,
    SOURCE_HALF_LIFE_DAYS,
    SOURCE_IGNORED,
    SOURCE_MAX_SHARE,
    SOURCE_MAYBE_SKIP,
    SOURCE_MIN_SHARE,
    SOURCE_MIN_STARTS,
    SOURCE_PLAY_RATE,
    SOURCE_PRIOR,
    SOURCE_WINDOW_DAYS,
)

if TYPE_CHECKING:
    from shijhon.playlists.service import Playlists
    from shijhon.taste import Taste


@dataclass(frozen=True)
class Learning:
    rates: dict[str, float] = field(default_factory=dict)
    ignored: frozenset[str] = frozenset()
    ignored_keys: frozenset[str] = frozenset()
    loves: tuple[str, ...] = ()

    def shares(self, sources: Iterable[str]) -> dict[str, float]:
        """Split the new-artist slots among the sources that have candidates."""
        rates = {s: self.rates.get(s, SOURCE_PLAY_RATE) for s in sources}
        if len(rates) <= 1:
            return dict.fromkeys(rates, 1.0)
        # With seven or more providers, a 15% minimum would consume every
        # place. Reserve half for learning when the usual minimum cannot fit.
        floor = SOURCE_MIN_SHARE
        if floor * len(rates) >= 1:
            floor = 0.5 / len(rates)

        def clipped(value: float) -> float:
            return min(SOURCE_MAX_SHARE, max(floor, value))

        # Find the common multiplier after applying both bounds. Normalizing after
        # clipping would push shares back outside their limits.
        low, high = 0.0, 1 / min(rates.values())
        for _ in range(52):
            middle = (low + high) / 2
            if sum(clipped(middle * v) for v in rates.values()) < 1:
                low = middle
            else:
                high = middle
        return {s: clipped(high * v) for s, v in rates.items()}


async def mark_loves(
    db: aiosqlite.Connection,
    owner: str,
    selected: list[Track],
    native_ids: list[str],
    at: float,
) -> None:
    """Consume pending Tune picks in the discovery publication's own transaction.

    The reaction itself stays active, including when listening is turned off. A
    catalog pick can now have a different ID in the library.
    """
    songs = {s.id for s in selected}.union(native_ids)
    # matched_edition may have replaced a catalog pick with the verified recording
    # on the edition already in the library. Keep the same strict match here.
    editions = {s.isrc: s for s in selected if s.source == "love" and s.isrc}
    if editions:
        rows = await db.execute_fetchall(
            "SELECT item_id, track FROM taste_steering WHERE owner_id=? AND action='love'"
            " AND consumed_at IS NULL AND undone_at IS NULL AND track IS NOT NULL"
            " AND json_extract(track, '$.isrc') IN (SELECT value FROM json_each(?))",
            [owner, json.dumps(list(editions))],
        )
        for item, saved in rows:
            original = json.loads(saved)
            actual = editions[original["isrc"]]
            if (
                original["clean"] == actual.clean
                and original["explicit"] == actual.explicit
                and same_recording(original, actual)
            ):
                songs.add(item)
    await library.expand_songs(db.execute_fetchall, songs)
    await db.execute(
        "UPDATE taste_steering SET consumed_at=? WHERE owner_id=? AND action='love'"
        " AND undone_at IS NULL AND consumed_at IS NULL AND created_at<=?"
        " AND item_id IN (SELECT value FROM json_each(?))",
        [at, owner, at, json.dumps(sorted(songs))],
    )


@dataclass(frozen=True)
class _Outcome:
    status: str
    plays: int = 0
    last_played: float | None = None


@dataclass
class _Listening:
    plays: list[float] = field(default_factory=list)
    starts: list[float] = field(default_factory=list)
    definite: list[float] = field(default_factory=list)
    probable: list[float] = field(default_factory=list)

    def during(self, start: float, end: float) -> _Outcome:
        """A play supersedes a skip. A start alone is no evidence of a skip."""
        left, right = bisect_left(self.plays, start), bisect_right(self.plays, end)
        if right > left:
            return _Outcome("played", right - left, self.plays[right - 1])
        for times, label in (
            (self.definite, "skipped"),
            (self.probable, "maybe_skipped"),
            (self.starts, "started"),
        ):
            if bisect_left(times, start) < bisect_right(times, end):
                return _Outcome(label)
        return _Outcome("not_started")


async def _listening(
    db: aiosqlite.Connection, owner: str, songs: set[str], start: float, now: float
) -> dict[str, _Listening]:
    """One pass over this person's logs, including offline plays in playback order."""
    events: dict[str, _Listening] = defaultdict(_Listening)
    async with db.execute(
        "WITH wanted AS MATERIALIZED (SELECT value FROM json_each(?))"
        " SELECT song_id, played_at AS at, 'play' AS kind FROM taste_plays"
        " WHERE owner_id=? AND played_at BETWEEN ? AND ? AND song_id IN wanted"
        " UNION ALL SELECT song_id, reported_at, 'start' FROM taste_now_playing"
        " WHERE owner_id=? AND reported_at BETWEEN ? AND ? AND song_id IN wanted"
        " UNION ALL SELECT song_id, started_at, kind FROM taste_skips"
        " WHERE owner_id=? AND started_at BETWEEN ? AND ? AND song_id IN wanted"
        " AND undone=0 ORDER BY at",
        [json.dumps(list(songs)), *([owner, start, now] * 3)],
    ) as cursor:
        async for ident, at, kind in cursor:
            event = events[ident]
            if kind == "play":
                event.plays.append(at)
            elif kind == "start":
                event.starts.append(at)
            elif kind == "definite":
                event.definite.append(at)
            else:
                event.probable.append(at)
    return events


async def learning(taste: Taste, owner: str) -> Learning:
    """Compute each source's posterior play rate with fading evidence.

    One song can credit several sources. A repeat on the same list is one trial.
    Wait for the full play window before treating an unstarted song as ignored.
    """
    pending = await taste.store.fetchall(
        "SELECT item_id FROM taste_steering WHERE owner_id=? AND action='love'"
        " AND undone_at IS NULL AND consumed_at IS NULL ORDER BY created_at DESC, id DESC",
        [owner],
    )
    loves = tuple(str(row[0]) for row in pending)
    if (await taste.steering.settings(owner)).stop_learning:
        return Learning(loves=loves)
    excluded = await taste.exclusions.current(owner)
    now = taste.logs.clock()
    since = now - EXPOSURES_KEEP_DAYS * DAY
    aliases: dict[str, set[str]] = defaultdict(set)
    async with taste.store.snapshot() as db:
        publications: dict[tuple[str, float], dict[str, set[str]]] = {}
        songs: set[str] = set()
        async with db.execute(
            "SELECT run, exposed_at, song_id, numbers, catalog_id FROM taste_exposures"
            " WHERE owner_id=? AND source <> 'radio' AND exposed_at BETWEEN ? AND ?",
            [owner, since, now],
        ) as cursor:
            async for run, at, song, numbers, catalog_id in cursor:
                # This is no trial, even for an ignore or the minimum-starts threshold.
                if song in excluded.songs or catalog_id in excluded.songs:
                    continue
                songs.add(song)
                if catalog_id:
                    aliases[song].add(catalog_id)
                sources = publications.setdefault((run, at), {}).setdefault(song, set())
                evidence = json.loads(numbers)
                if (source := evidence.get("source")) and not evidence.get("provider"):
                    sources.add(source)
                sources.update(k[4:] for k, v in evidence.items() if k.startswith("via_") and v)
        if not songs:
            return Learning(loves=loves)
        events = await _listening(db, owner, songs, min(at for _, at in publications), now)
    positive: Counter[str] = Counter()
    negative: Counter[str] = Counter()
    ignored: set[str] = set()
    for (_, at), tracks in publications.items():
        end = at + SOURCE_WINDOW_DAYS * DAY
        weight = 0.5 ** ((now - at) / (SOURCE_HALF_LIFE_DAYS * DAY))
        outcomes = {s: events[s].during(at, end).status for s in tracks}
        enough = sum(v != "not_started" for v in outcomes.values()) >= SOURCE_MIN_STARTS
        for song, status in outcomes.items():
            if status == "played":
                for source in tracks[song]:
                    positive[source] += weight
                continue
            if not enough:
                continue
            if status == "skipped":
                loss = 1.0
            elif status == "maybe_skipped":
                loss = SOURCE_MAYBE_SKIP
            elif status == "not_started" and end <= now <= at + NOW_PLAYING_KEEP_DAYS * DAY:
                # Once the start log expires, absence of a start means nothing.
                loss = SOURCE_IGNORED
                if now <= at + IGNORED_DAYS * DAY and not events[song].during(at, now).plays:
                    ignored.add(song)
            else:
                continue
            for source in tracks[song]:
                negative[source] += loss * weight
    rates = {
        s: (SOURCE_PRIOR * SOURCE_PLAY_RATE + positive[s])
        / (SOURCE_PRIOR + positive[s] + negative[s])
        for s in positive.keys() | negative.keys()
    }
    keys: set[str] = set()
    if ignored:
        async with (
            taste.store.snapshot() as db,
            db.execute(
                "SELECT artist, title FROM collection_tracks WHERE library_id=? AND present=1"
                " AND song_id IN (SELECT value FROM json_each(?))",
                [taste.logs.library_id, json.dumps(list(ignored))],
            ) as cursor,
        ):
            async for artist, title in cursor:
                keys.add(music_key(artist, title))
    if taste.steering.stopped(owner):
        return Learning(loves=loves)
    catalog_ids = {c for s in ignored for c in aliases.get(s, ())}
    return Learning(rates, frozenset(ignored | catalog_ids), frozenset(keys), loves)


async def _missing(
    service: Playlists, connection: Connection, missing: set[str], page: set[str]
) -> dict[str, dict[str, Any]]:
    """Distinguish a removal from the playlist from a song leaving the library.

    Check with Navidrome for the requested page. A large import can lose thousands
    of songs at once, so use the local library index for the rest of the summary.
    """
    available: dict[str, dict[str, Any]] = {}
    if len(missing) > 100:
        others = missing - page
        missing = missing & page
        async with (
            service.repo.store.snapshot() as db,
            db.execute(
                "SELECT t.song_id, f.item_id FROM collection_tracks t"
                " LEFT JOIN collection_favorites f"
                " ON f.owner_id=? AND f.library_id=t.library_id AND f.kind='song'"
                " AND f.item_id=t.song_id WHERE t.library_id=? AND t.present=1"
                " AND t.song_id IN (SELECT value FROM json_each(?))",
                [connection.user_id, service.requests.library, json.dumps(list(others))],
            ) as cursor,
        ):
            async for song, favorite in cursor:
                available[song] = {"starred": bool(favorite)}
    for ident in missing:
        try:
            answer = await service.client.call(connection, "getSong", [("id", ident)])
        except ErrorAnswer as exc:
            if exc.code == 70:
                continue
            raise
        song = answer.get("song")
        if isinstance(song, dict) and song.get("id") == ident:
            available[ident] = song
    return available


async def playlist_feedback(
    service: Playlists,
    connection: Connection,
    request_id: str,
    *,
    read_ratings: bool = False,
    offset: int = 0,
    limit: int = 100,
) -> dict[str, Any]:
    """For the account's latest publication, count song positions and page in that order.

    Plays anywhere after publication count, including replays. Only the explicitly
    listed fields leave here. In particular a native entry carries a rating and the
    hidden set can include one-star items, so never return raw entries or hide reasons.
    """
    if offset < 0 or not 1 <= limit <= 100:
        raise PlaylistError("Use a nonnegative offset and a limit from 1 to 100.")
    owner = connection.user_id
    mix, _ = await Changes(service).mix(owner, request_id)
    taste = service.taste
    if taste is None:
        raise PlaylistError("Playlist feedback is not ready yet.")
    store = service.repo.store
    # An import may contain many thousands of tracks. Leave the review, catalog
    # releases and the rest of the publication data in the database.
    async with store.snapshot() as db:
        cursor = await db.execute(
            "SELECT r.id, r.created, json_extract(r.data, '$.published_at') AS published_at,"
            " COALESCE(json_extract(r.data, '$.playlist_ids'),"
            " json_extract(r.data, '$.native_ids')) AS ids"
            " FROM playlist_runs r JOIN playlist_mixes m ON m.id=r.mix"
            " WHERE r.mix=? AND m.owner=? AND r.state='published'"
            " ORDER BY r.created DESC LIMIT 1",
            [request_id, owner],
        )
        run = await cursor.fetchone()
        if not run or not mix["playlist_id"] or not run["ids"]:
            raise PlaylistError("This playlist has no publication yet.")
        exposures = await db.execute_fetchall(
            "SELECT exposed_at, song_id, catalog_id FROM taste_exposures"
            " WHERE owner_id=? AND run=? AND source <> 'radio'",
            [owner, run["id"]],
        )
    ids: list[str] = json.loads(run["ids"])
    current = await service.client.playlist(connection, mix["playlist_id"])
    entries = dicts(current.get("entry"))
    if (
        current.get("id") != mix["playlist_id"]
        or current.get("songCount", len(entries)) != len(entries)
        or any(not s.get("id") for s in entries)
    ):
        raise PlaylistError("Navidrome did not return the complete playlist.")
    counts = Counter(s["id"] for s in entries)
    metadata = {s["id"]: s for s in entries}
    metadata.update(
        await _missing(
            service, connection, set(ids) - metadata.keys(), set(ids[offset : offset + limit])
        )
    )

    # Before publication timestamps were kept, a run could have waited at review
    # for days. In that case the native playlist's last change is a safe lower
    # bound for listening evidence, even if it omits plays before a later edit.
    published = run["published_at"] or min((e[0] for e in exposures), default=None)
    since = published or played_at(current.get("changed"))
    catalog = {s: c for _, s, c in exposures if c}
    hidden = await taste.steering.hidden(owner)
    enabled = not (await taste.steering.settings(owner)).stop_learning
    now = taste.logs.clock()
    events: dict[str, _Listening] = {}
    if enabled and since is not None:
        async with store.snapshot() as db:
            events = await _listening(db, owner, set(ids), max(run["created"], since), now)
    summary: Counter[str] = Counter()
    tracks = []
    for i, ident in enumerate(ids):
        song = metadata.get(ident, {})
        removed = counts[ident] <= 0 and bool(song)
        counts[ident] -= 1
        outcome = (
            events[ident].during(since, now)
            if enabled and since is not None
            else _Outcome("unknown")
        )
        favorite = bool(song.get("starred"))
        summary["started"] += outcome.status not in ("not_started", "unknown")
        if outcome.status in ("played", "skipped", "maybe_skipped"):
            summary[outcome.status] += 1
        summary["favorited"] += favorite
        summary["removed"] += removed
        summary["unavailable"] += not song
        if not offset <= i < offset + limit:
            continue
        hidden_song = (
            catalog.get(ident) in hidden.songs
            or hidden.hides(ident, str(song.get("albumId", "")), (a for a, _ in people(song)))
            or bool(hidden.artist_names.intersection(artist_names(song.get("artist"))))
        )
        tracks.append(
            {
                "position": i + 1,
                "id": ident,
                **{k: song.get(k, "") for k in ("artist", "title", "album")},
                "outcome": "removed" if removed else outcome.status,
                "plays": outcome.plays,
                "last_played": outcome.last_played,
                "favorited": favorite,
                "hidden": hidden_song,
                "available": bool(song),
                **({"rating": song.get("userRating")} if read_ratings else {}),
            }
        )
    latest = await store.fetchone(
        "SELECT r.id FROM playlist_runs r JOIN playlist_mixes m ON m.id=r.mix"
        " WHERE r.mix=? AND m.owner=? AND r.state IN ('published','publishing','uncertain')"
        " ORDER BY r.created DESC LIMIT 1",
        [request_id, owner],
    )
    if enabled and taste.steering.stopped(owner):
        raise PlaylistError("Listening settings changed. Check the playlist again.")
    if not latest or latest["id"] != run["id"]:
        raise PlaylistError("This playlist is changing. Check it again after publication.")
    return {
        "request_id": request_id,
        "run_id": run["id"],
        "playlist_id": mix["playlist_id"],
        "published_at": published,
        "listening_since": since if enabled else None,
        "songs": len(ids),
        **{
            k: summary[k]
            for k in (
                "started",
                "played",
                "skipped",
                "maybe_skipped",
                "favorited",
                "removed",
                "unavailable",
            )
        },
        "listened": bool(summary["started"]),
        "offset": offset,
        "has_more": offset + limit < len(ids),
        "tracks": tracks,
    }

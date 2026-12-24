"""Candidates for a discovery mix, before resolving the selected recordings.

Read the person's own started albums, taste and listening history. Other sources
add names or IDs, never a library write. Interactive callers use local data only.
"""

from __future__ import annotations

import contextlib
import json
import math
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import lru_cache
from typing import TYPE_CHECKING, Any

import anyio

from shijhon.collection.policy import kept_albums, library_profile_id
from shijhon.matching.normalize import artist_names, credit_names, fold, lead_credit
from shijhon.playlists.discovery_cache import DiscoveryCache, key
from shijhon.playlists.facts import Facts
from shijhon.playlists.listenbrainz import ListenBrainz, ListeningUnavailable
from shijhon.playlists.model import Connection, Definition, Track, music_key
from shijhon.playlists.related import SEED_LIMIT, Batch, Seed, Song, related
from shijhon.playlists.resolve import native_track, same_recording, searched
from shijhon.playlists.sound import SoundUnavailable
from shijhon.taste import Taste
from shijhon.taste.exclusions import Excluded
from shijhon.taste.library import song_from_row
from shijhon.taste.steering import Hidden, Levels, Settings
from shijhon.taste.tuning import (
    ALBUM_DAYS,
    ARTIST_SECONDS,
    ARTIST_SEEDS,
    COLD_ALBUM,
    DAY,
    DEEP_ARTISTS,
    DEPTH,
    EXPLICIT_AFFINITY,
    EXPLICIT_PLAYS,
    FORGOTTEN_DAYS,
    FORGOTTEN_SONGS,
    HALF_LIFE_DAYS,
    LIBRARY_SONGS,
    OPTIONAL_SECONDS,
    POPULAR_DAYS,
    POPULARITY_SONGS,
    SEED_FAVORITE,
    SEEDS,
    SEEDS_PER_ARTIST,
    SIMILAR_DAYS,
    SONGS_PER_ARTIST,
    SONGS_PER_NEIGHBOR,
    SOUND_SONGS,
    TAG_DAYS,
    TAG_SONGS,
    W_PLAY,
)
from shijhon.views.ids import album_id

if TYPE_CHECKING:
    from shijhon.playlists.history import Influences
    from shijhon.playlists.service import Playlists
    from shijhon.taste.profile import ArtistTaste
    from shijhon.taste.steering import Entry


@lru_cache(maxsize=2048)
def _artist(credit: str) -> str:
    return fold(lead_credit(credit))


@dataclass
class Candidate:
    wanted: dict[str, Any]
    source: str
    artist_id: str = ""
    artist_ids: tuple[str, ...] = ()
    album_id: str = ""
    track: Track | None = None
    affinity: float = 0
    momentum: float = 0
    tags: dict[str, float] = field(default_factory=dict)
    tag: float = 0
    popularity: float = 0
    album_played: bool = False
    new_artist: bool = False
    similarity: float = 0
    support: int = 0
    neighbor: float = 0
    disliked: float = 0
    loved: bool = False
    reason: str = ""
    last_played: float | None = None
    new_song: bool | None = True
    weekly_lead: str = ""
    familiar_guest: bool = False
    seed_artist: str = ""
    listeners: int | None = None
    provider: str = ""

    @property
    def channel(self) -> str:
        """Learn each provider's share without changing the displayed kind of music."""
        return self.provider or self.source


@dataclass
class WeeklyArtists:
    """One listener's evidence for both proposed and resolved Discover Weekly credits."""

    known: set[str] = field(default_factory=set)
    ids: set[str] = field(default_factory=set)
    # Navidrome's lead comes first, even when the display credit lists guests first.
    indexed: dict[str, tuple[tuple[str, str], ...]] = field(default_factory=dict)
    influences: Influences = field(default_factory=dict)
    neighbors: dict[str, str] = field(default_factory=dict)
    mbids: dict[str, str] = field(default_factory=dict)

    @staticmethod
    @lru_cache(maxsize=2048)
    def first(credit: str) -> str:
        """Fallback when a source only supplies the display credit."""
        return (credit_names(credit) or [credit])[0]

    def lead(self, credit: str, song: str = "") -> str:
        if people := self.indexed.get(song):
            return lead_credit(people[0][1])
        return lead_credit(self.first(credit))

    def remember(self, credit: str, song: str = "") -> None:
        if people := self.indexed.get(song):
            self.ids.add(people[0][0])
        else:
            self.known.add(_artist(credit))
        self.known.add(fold(self.lead(credit, song)))

    def familiar(self, credit: str, song: str) -> bool:
        if people := self.indexed.get(song):
            return people[0][0] in self.ids or _artist(people[0][1]) in self.known
        return _artist(credit) in self.known or _artist(self.first(credit)) in self.known

    def classify(self, candidate: Candidate) -> None:
        credit = candidate.wanted["artist"]
        song = candidate.track.id if candidate.track else ""
        candidate.weekly_lead = self.lead(credit, song)
        candidate.new_artist = not self.familiar(credit, song)
        if candidate.source == "together":
            key = music_key(credit, candidate.wanted["title"])
            if weights := self.influences.get(key):
                candidate.seed_artist = fold(max(weights, key=weights.__getitem__))
        people = self.indexed.get(song, ())
        if people and (len(people) > 1 or people[0][1] == credit):
            candidate.familiar_guest = any(
                aid in self.ids or _artist(name) in self.known for aid, name in people[1:]
            )
        else:
            candidate.familiar_guest = bool(self.known.intersection(artist_names(credit)))


@dataclass
class _Library:
    weekly: WeeklyArtists | None = None
    # Several passes over the same plays use the same recording keys. Share
    # them only within this selection, with a bound even for a long import.
    key_for: Callable[[str, str], str] = field(
        default_factory=lambda: lru_cache(maxsize=32768)(music_key)
    )
    by_id: dict[str, Candidate] = field(default_factory=dict)
    by_key: dict[str, Candidate] = field(default_factory=dict)
    started: Counter[str] = field(default_factory=Counter)
    played: dict[str, float] = field(default_factory=dict)
    favorites: set[str] = field(default_factory=set)
    hidden_songs: set[str] = field(default_factory=set)
    hidden_artists: set[str] = field(default_factory=set)
    down: set[str] = field(default_factory=set)
    rated_down: list[tuple[str, str]] = field(default_factory=list)
    names: dict[str, str] = field(default_factory=dict)
    ids: dict[str, str] = field(default_factory=dict)

    def excluded(self, artist: str, title: str) -> bool:
        return bool(
            (
                self.hidden_artists
                and (
                    _artist(artist) in self.hidden_artists
                    or self.hidden_artists.intersection(artist_names(artist))
                )
            )
            or (self.hidden_songs and self.key_for(artist, title) in self.hidden_songs)
        )

    def history(self, listens: list[dict[str, Any]]) -> tuple[dict[str, float], str]:
        latest: dict[str, float] = {}
        native: set[str] = set()
        for play in listens:
            k = self.key_for(play["artist"], play["title"])
            latest[k] = max(latest.get(k, 0), play["at"])
            if play.get("id"):
                native.add(play["id"])
        return latest, json.dumps(sorted(native))


def _read_library(
    result: _Library,
    rows: list[Any],
    hidden: Hidden,
    levels: Levels,
    listens: dict[str, float],
    rated_down: set[str],
    cutoff: float,
) -> None:
    weekly = result.weekly
    for row in rows:
        ident, artist, title = row["song_id"], row["artist"], row["title"]
        if not (ident and artist and title):
            continue
        album = row["album_id"]
        fallback = weekly.first(artist) if weekly else artist
        song = song_from_row(ident, album, row["artist_id"], fallback, row["metadata"])
        artists = tuple(a[0] for a in song.artists) or (row["artist_id"],)
        for aid, name in song.artists:
            result.names[_artist(name)] = name
            result.ids[_artist(name)] = aid
            if aid in hidden.artists:
                result.hidden_artists.add(_artist(name))
            if levels.artists.get(aid, 1) < 1:
                result.down.add(_artist(name))
        k = result.key_for(artist, title)
        if hidden.hides(ident, album, artists):
            result.hidden_songs.add(k)
            if ident in rated_down:
                result.rated_down.append((artist, title))
            continue
        try:
            meta = json.loads(row["metadata"])
            track = native_track(
                {
                    **(meta if isinstance(meta, dict) else {}),
                    "id": ident,
                    "artist": artist,
                    "title": title,
                    "album": row["album"],
                    "duration": row["duration"],
                    "year": row["year"],
                }
            )
        except (ValueError, TypeError):
            continue
        at = max(float(row["played"]), listens.get(k, 0))
        if at:
            result.played[k] = max(at, result.played.get(k, 0))
        if row["favorite"]:
            result.favorites.add(ident)
        if weekly:
            if song.artists:
                weekly.indexed[ident] = song.artists
            if at or row["favorite"]:
                weekly.remember(artist, ident)
        if album and (at >= cutoff or row["favorite"]):
            result.started[album] += 1
        candidate = Candidate(
            wanted={
                "artist": artist,
                "title": title,
                "album": track.album,
                "duration": track.duration,
                "lastfm": False,
                "score": 0.0,
            },
            source="library",
            track=track,
            artist_id=artists[0],
            artist_ids=artists,
            album_id=album,
        )
        result.by_id[ident] = candidate
        result.by_key.setdefault(k, candidate)


def _heard(
    lib: _Library, rows: list[Any], hidden: Hidden, latest: dict[str, float], cutoff: float
) -> None:
    """Keep the evidence of plays outside the candidate limit.

    A play can start an album or rule out another copy of the recording. It
    doesn't need a full Track or a place among the songs we can choose.
    """
    for row in rows:
        ident, artist, title = row["song_id"], row["artist"], row["title"]
        if ident in lib.by_id or not (ident and artist and title):
            continue
        album = row["album_id"]
        key = lib.key_for(artist, title)
        if hidden or lib.weekly:
            fallback = lib.weekly.first(artist) if lib.weekly else artist
            song = song_from_row(ident, album, row["artist_id"], fallback, row["metadata"])
            if hidden.hides(ident, album, [a[0] for a in song.artists] or [row["artist_id"]]):
                lib.hidden_songs.add(key)
                continue
            if lib.weekly:
                if song.artists:
                    lib.weekly.ids.add(song.artists[0][0])
                    lib.weekly.known.add(_artist(song.artists[0][1]))
                else:
                    lib.weekly.remember(artist)
        at = max(float(row["played"]), latest.get(key, 0))
        if at:
            lib.played[key] = max(at, lib.played.get(key, 0))
        if album and (at >= cutoff or row["favorite"]):
            lib.started[album] += 1


async def _library(
    taste: Taste,
    owner: str,
    hidden: Hidden,
    levels: Levels,
    listens: list[dict[str, Any]],
    *,
    settings: Settings,
    excluded: Excluded | None = None,
    gems: bool = False,
    playable: bool = False,
    weekly: WeeklyArtists | None = None,
) -> _Library:
    """An album is eligible across library views if an account started it. Keep
    the long query off the writer connection and metadata parsing off the event loop."""
    library = taste.profiles.library_id
    if excluded is None:
        excluded = await taste.exclusions.current(owner)
        listens = await excluded.filter(listens)
    kept = kept_albums(
        owner, library, keys={"owner": ":owner", "library": ":lib", "profile": ":profile"}
    )
    lib = _Library(weekly=weekly, hidden_artists=set(hidden.artist_names))
    latest, native = await anyio.to_thread.run_sync(lib.history, listens)
    cutoff = time.time() - ALBUM_DAYS * DAY
    async with taste.store.snapshot() as db:
        disliked: set[str] = set()
        if settings.rating_steering and hidden.songs:
            cursor = await db.execute(
                "SELECT r.item_id FROM taste_ratings r LEFT JOIN taste_profiles p"
                " ON p.owner_id=r.owner_id WHERE r.owner_id=? AND r.kind='song' AND r.rating=1"
                " AND (? OR r.first_seen > coalesce(p.ratings_first,-1))",
                [owner, settings.earlier_ratings],
            )
            disliked = {str(row[0]) for row in await cursor.fetchall()} & hidden.songs
        # Include the whole album of a play or favorite, even when only one song
        # joined Your library. Never take the history or earlier choices of others.
        evidence = (
            "WITH favorites AS (SELECT item_id FROM collection_favorites"
            " WHERE owner_id=:owner AND library_id=:lib AND kind='song'),"
            " loved AS (SELECT item_id FROM taste_steering WHERE owner_id=:owner"
            " AND action='love' AND undone_at IS NULL AND consumed_at IS NULL),"
            " plays AS (SELECT track_key,played_at FROM collection_history"
            " WHERE owner_id=:owner AND library_id=:lib AND played_at>0 AND NOT :stopped"
            " AND track_key NOT IN (SELECT value FROM json_each(:excluded))),"
            " native AS (SELECT value FROM json_each(:native))"
        )
        params = {
            "owner": owner,
            "lib": library,
            "stopped": settings.stop_learning,
            "excluded": json.dumps(sorted(excluded.tracks)),
            "cutoff": cutoff,
            "native": native,
            "albums": json.dumps(sorted(hidden.albums)),
            "artists": json.dumps(sorted(hidden.artists)),
            "songs": json.dumps(sorted(hidden.songs)),
            "maximum": LIBRARY_SONGS,
            "profile": library_profile_id(owner),
        }
        eligible = (
            evidence + ", started AS (SELECT album_id FROM collection_tracks"  # noqa: S608
            " WHERE library_id=:lib AND present=1 AND album_id<>'' AND"
            " (song_id IN favorites OR track_key IN (SELECT track_key FROM plays"
            " WHERE played_at>=:cutoff) OR song_id IN native)),"
            " earlier AS (SELECT m.track_key FROM collection_membership m"
            " JOIN collection_profiles p ON p.owner_id=m.owner_id AND p.id=m.profile_id"
            " WHERE m.library_id=:lib AND m.owner_id=:owner AND m.saved=1"
            " AND p.earlier=1 AND p.archived=0)"
            " SELECT t.song_id,t.artist,t.title,t.album_id,t.album,t.artist_id,t.duration,t.year,"
            " t.metadata,coalesce(h.played_at,0) AS played, t.song_id IN favorites AS favorite"
            " FROM collection_tracks t LEFT JOIN plays h ON h.track_key=t.track_key"
            " WHERE t.library_id=:lib AND t.present=1 AND (t.album_id IN started"
            " OR t.album_id IN (SELECT value FROM json_each(:albums))"
            " OR t.artist_id IN (SELECT value FROM json_each(:artists))"
            " OR t.song_id IN (SELECT value FROM json_each(:songs))"
            " OR t.track_key IN earlier OR h.played_at>0"
            " OR t.song_id IN loved"
            " OR t.album_id IN (" + kept.sql + "))"
        )
        loved = " t.song_id IN loved DESC,"
        unheard = " (h.played_at IS NULL AND t.song_id NOT IN native) DESC,"
        order = " t.album_id IN started DESC, favorite DESC, played DESC, t.song_id LIMIT :maximum"
        rows = list(
            await db.execute_fetchall(
                eligible + " ORDER BY" + loved + (unheard if gems else "") + order, params
            )
        )
        # A long run of recent plays can use every slot even though none
        # qualifies as forgotten. Home and Tune need playable songs. In that
        # case prefer unheard songs, then older plays. Keep the evidence below.
        recent = time.time() - FORGOTTEN_DAYS * DAY
        full = len(rows) == LIBRARY_SONGS
        retry = playable and full and all(row["played"] > recent for row in rows)
        if retry:
            rows = list(
                await db.execute_fetchall(
                    eligible + " ORDER BY" + unheard + " (played <= :recent) DESC," + order,
                    {**params, "recent": recent},
                )
            )
        if (gems or weekly or retry) and full:
            await anyio.to_thread.run_sync(
                _read_library, lib, rows, hidden, levels, latest, disliked, cutoff
            )
            # Same snapshot and account, with no second set of candidates.
            cursor = await db.execute(
                evidence + " SELECT t.song_id,t.artist,t.title,t.album_id,t.artist_id,"  # noqa: S608
                " CASE WHEN :need_credits THEN t.metadata END AS metadata,"
                " coalesce(h.played_at,0) AS played,t.song_id IN favorites AS favorite"
                " FROM collection_tracks t LEFT JOIN plays h ON h.track_key=t.track_key"
                " WHERE t.library_id=:lib AND t.present=1 AND (h.played_at>0"
                " OR t.song_id IN native OR t.song_id IN favorites)",
                {**params, "need_credits": bool(hidden or weekly)},
            )
            while batch := await cursor.fetchmany(500):
                await anyio.to_thread.run_sync(_heard, lib, list(batch), hidden, latest, cutoff)
            return lib
    await anyio.to_thread.run_sync(
        _read_library, lib, rows, hidden, levels, latest, disliked, cutoff
    )
    return lib


def _named(artist: str, title: str, source: str, score: float, reason: str) -> Candidate:
    return Candidate(
        {
            "artist": artist,
            "title": title,
            "duration": 0,
            "album": "",
            "lastfm": False,
            "score": score,
            "reason": reason,
        },
        source,
        reason=reason,
    )


@dataclass
class _Taste:
    affinity: dict[str, float] = field(default_factory=dict)
    momentum: dict[str, float] = field(default_factory=dict)
    neighbor: defaultdict[str, float] = field(default_factory=lambda: defaultdict(float))
    known: set[str] = field(default_factory=set)
    seeds: list[dict[str, Any]] = field(default_factory=list)
    examples: dict[str, dict[str, Any]] = field(default_factory=dict)
    titles: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    last: dict[str, float] = field(default_factory=dict)
    cold: bool = False
    reactions: dict[str, Track] = field(default_factory=dict)


def _profile(
    artists: list[tuple[ArtistTaste, float]],
    choices: list[Entry],
    lib: _Library,
    definition: Definition,
    listens: list[dict[str, Any]],
    levels: Levels,
    stopped: bool,
) -> _Taste:
    profile = _Taste(last=lib.played.copy())
    now = time.time()
    for artist, value in artists:
        name = _artist(artist.name)
        if lib.weekly and (value > 0 or (not stopped and artist.play_count)):
            lib.weekly.ids.add(artist.artist_id)
            lib.weekly.known.add(name)
        if value > 0:
            profile.affinity[name] = value
            profile.known.add(name)
        profile.momentum[name] = artist.momentum if not stopped else 0
        lib.names[name] = artist.name
        lib.ids[name] = artist.artist_id
        if levels.artists.get(artist.artist_id, 1) < 1:
            lib.down.add(name)
    for choice in choices:
        if choice.kind == "song" and choice.track:
            if choice.action == "not_for_me":
                lib.hidden_songs.add(choice.track.key)
            elif choice.action == "love":
                profile.reactions[choice.item_id] = choice.track
        if choice.kind == "artist" and choice.name:
            if choice.action == "hide":
                lib.hidden_artists.add(_artist(choice.name))
            if choice.action == "turn_off":
                lib.down.add(_artist(choice.name))
    # A chosen history can include music this library never held.
    fading: defaultdict[str, float] = defaultdict(float)
    for listen in listens:
        artist, title = listen["artist"], listen["title"]
        if lib.excluded(artist, title):
            continue
        name = _artist(artist)
        k = lib.key_for(artist, title)
        profile.last[k] = max(profile.last.get(k, 0), listen["at"])
        if lib.weekly:
            lib.weekly.remember(artist, listen.get("id", ""))
        profile.known.add(name)
        lib.names.setdefault(name, artist)
        if name not in lib.down:
            profile.seeds.append(listen)
            fading[name] += listen.get("plays", 1) * 2 ** (
                -max(0, now - listen["at"]) / (DAY * HALF_LIFE_DAYS)
            )
    for name, value in fading.items():
        profile.affinity.setdefault(name, W_PLAY * math.log1p(value))

    albums: dict[str, set[str]] = defaultdict(set)
    for ident, c in lib.by_id.items():
        track = c.track
        assert track is not None
        name = _artist(track.artist)
        albums[name].add(c.album_id)
        if ident in lib.favorites or lib.key_for(track.artist, track.title) in lib.played:
            profile.known.add(name)
        if ident in lib.favorites:
            profile.affinity.setdefault(name, 1)
            if name not in lib.down:
                profile.seeds.append({**c.wanted, "id": ident, "at": now, "plays": SEED_FAVORITE})

    explicit = [(name, None) for name in definition.seed_artists]
    for name, song in [*explicit, *[(s.artist, s) for s in definition.seed_songs]]:
        folded = _artist(name)
        if folded in lib.down or lib.excluded(name, song.title if song else ""):
            continue
        profile.affinity[folded] = max(profile.affinity.get(folded, 0), EXPLICIT_AFFINITY)
        profile.known.add(folded)
        lib.names[folded] = name
        if song is not None:
            profile.seeds.append({**song.wanted(), "at": now, "plays": EXPLICIT_PLAYS})
    if not profile.affinity:
        profile.cold = True
        profile.affinity.update(
            {name: COLD_ALBUM * math.log1p(len(ids)) for name, ids in albums.items()}
        )
    for seed in profile.seeds:
        name = _artist(seed["artist"])
        if name not in profile.examples or seed.get("plays", 1) > profile.examples[name].get(
            "plays", 1
        ):
            profile.examples[name] = seed
        titles = profile.titles[name]
        if len(titles) < 5 and seed["title"] not in titles:
            titles.append(seed["title"])
    for c in lib.by_id.values():
        artist, title = c.wanted["artist"], c.wanted["title"]
        name = _artist(artist)
        lib.names.setdefault(name, artist)
        titles = profile.titles[name]
        if len(titles) < 5 and title not in titles:
            titles.append(title)
    if lib.weekly:
        lib.weekly.known.update(profile.known)
    return profile


async def _artists(
    listening: ListenBrainz,
    cache: DiscoveryCache,
    lib: _Library,
    profile: _Taste,
    depth: int,
    results: list[Candidate],
) -> None:
    """Neighbor support from the strongest artists. Ask for the two sources in
    turn, so one slow source cannot use the entire generation budget."""
    seeds = [
        name
        for name in sorted(profile.affinity, key=lambda n: -profile.affinity[n])
        if name not in lib.down and name not in lib.hidden_artists
    ][:ARTIST_SEEDS]
    ids: dict[str, str] = {}
    neighbors: dict[str, str] = lib.weekly.neighbors if lib.weekly else {}
    # Keep a confirmed match under its artist name. An empty lookup is specific
    # to the titles tried, so new songs give the next generation another chance.
    matches = {name: key("artist", name) for name in seeds}
    misses = {name: key("unknown", name, profile.titles[name]) for name in seeds}
    await cache.load([*matches.values(), *misses.values()])
    missing = [
        name
        for name in seeds
        if matches[name] not in cache.saved and misses[name] not in cache.saved
    ]
    if not cache.local and missing:
        # A failed lookup must leave the other artists' cached lists available.
        with contextlib.suppress(ListeningUnavailable):
            await listening.lookup_songs(
                [(lib.names[name], title) for name in missing for title in profile.titles[name]]
            )
            for name in missing:
                artist = await listening.artist_id(lib.names[name], profile.titles[name])
                cache.keep(matches[name] if artist else misses[name], artist, SIMILAR_DAYS)
    for name, match in matches.items():
        if cached := cache.saved.get(match):
            ids[name] = cached

    fingerprint = listening.token_fingerprint()
    await cache.load([key("neighbors", artist) for artist in ids.values()])
    await cache.load([key("top", fingerprint, artist) for artist in ids.values()])

    async def top(name: str, artist: str, deeper: bool) -> None:
        k = key("top", fingerprint, artist)
        if k not in cache.saved and not cache.local:
            found = await listening.top_songs(artist)
            if fingerprint == listening.token_fingerprint():
                cache.keep(k, found, POPULAR_DAYS)
        count = SONGS_PER_ARTIST if deeper else SONGS_PER_NEIGHBOR
        for rank, (credit, title, pop) in enumerate(cache.saved.get(k, [])[:count], 1):
            if lib.excluded(credit, title) or music_key(credit, title) in profile.last:
                continue
            c = _named(
                credit,
                title,
                "deeper" if deeper else "similar",
                (1 if deeper else profile.neighbor[name]) / rank,
                f"More from {lib.names[name]}"
                if deeper
                else f"Similar to {lib.names[neighbors[name]]}",
            )
            c.popularity = pop
            c.neighbor = profile.neighbor.get(name, 0)
            if lib.weekly:
                c.seed_artist = name if deeper else neighbors[name]
            results.append(c)

    async def more() -> None:
        for name, artist in list(ids.items())[:DEEP_ARTISTS]:
            with contextlib.suppress(ListeningUnavailable):
                await top(name, artist, True)

    async def similar() -> None:
        suggest: dict[str, str] = {}
        strongest: dict[str, float] = {}
        for name, artist in ids.items():
            k = key("neighbors", artist)
            if k not in cache.saved and not cache.local:
                try:
                    related = await listening.neighbors(artist)
                except ListeningUnavailable:
                    continue
                cache.keep(k, related, SIMILAR_DAYS)
            for other, title, score in cache.saved.get(k, [])[:depth]:
                n = _artist(title)
                if not other or n in lib.hidden_artists or n in profile.known:
                    continue
                weight = profile.affinity[name] * score
                if not lib.weekly:
                    suggest[n] = other
                    neighbors.setdefault(n, name)
                elif n not in strongest or weight > strongest[n]:
                    # Credit the strongest link, not whichever list arrived first.
                    suggest[n], neighbors[n], strongest[n] = other, name, weight
                    lib.weekly.mbids[lead_credit(title)] = other
                lib.names.setdefault(n, title)
                profile.neighbor[n] += weight
        high = max(profile.neighbor.values(), default=1) or 1
        for n in profile.neighbor:
            profile.neighbor[n] /= high
        selected = sorted(profile.neighbor, key=lambda n: -profile.neighbor[n])
        if lib.weekly:
            # Give each starting artist a turn before the next round of lookups.
            # Otherwise a single favorite can fill the shortlist before ranking.
            turns: Counter[str] = Counter()
            positions = {}
            for n in selected:
                positions[n] = turns[neighbors[n]]
                turns[neighbors[n]] += 1
            selected.sort(key=positions.__getitem__)
        selected = selected[:depth]
        await cache.load([key("top", fingerprint, suggest[n]) for n in selected])
        for n in selected:
            with contextlib.suppress(ListeningUnavailable):
                await top(n, suggest[n], False)

    async with anyio.create_task_group() as group:
        group.start_soon(more)
        group.start_soon(similar)


def _recommendations(lib: _Library, profile: _Taste, batch: Batch) -> list[Candidate]:
    """Keep the strongest seed per recording and provider. Ranking credits every provider."""
    best: dict[tuple[str, str], Candidate] = {}
    high = max(profile.affinity.values(), default=1) or 1

    def add(song: Song, provider: str, seed: str, score: float, *, direct: bool) -> None:
        key = lib.key_for(song.artist, song.title)
        if key in profile.last or lib.excluded(song.artist, song.title):
            return
        prior = best.get((provider, key))
        if prior and prior.wanted["score"] >= score:
            return
        reason = f"Similar to {lib.names[seed]}"
        if direct:
            reason = f"Similar to {profile.examples[seed]['title']} by {lib.names[seed]}"
        c = _named(song.artist, song.title, "together" if direct else "similar", score, reason)
        c.wanted.update(album=song.album, isrc=song.isrc, duration=song.duration)
        c.provider = provider
        c.seed_artist = seed
        if direct:
            c.similarity, c.support = score, 1
        best[provider, key] = c

    for (provider, seed), artists in batch.artists.items():
        for rank, other in enumerate(artists, 1):
            name = _artist(other.name)
            if name in profile.known or name in lib.hidden_artists or name in lib.down:
                continue
            weight = profile.affinity[seed] / (high * rank)
            if weight > profile.neighbor[name]:
                profile.neighbor[name] = weight
                if lib.weekly:
                    lib.weekly.neighbors[name] = seed
            for position, song in enumerate(batch.top.get(fold(other.name), ()), 1):
                add(song, provider, seed, weight / position, direct=False)
    for (provider, seed), songs in batch.songs.items():
        for rank, song in enumerate(songs, 1):
            add(song, provider, seed, profile.affinity[seed] / (high * rank), direct=True)
    return list(best.values())


def _sound_seeds(lib: _Library, profile: _Taste) -> list[str]:
    # An imported history may have no matches, even after its last song.
    seeds: list[str] = []
    counts: Counter[str] = Counter()
    for seed in profile.seeds:
        ident = seed.get("id")
        if not ident:
            match = lib.by_key.get(lib.key_for(seed["artist"], seed["title"]))
            if match and match.track:
                ident = match.track.id
        if ident and ident not in seeds:
            if lib.weekly:
                lead = lib.weekly.lead(seed["artist"], ident)
                if counts[lead] >= SEEDS_PER_ARTIST:
                    continue
                counts[lead] += 1
            seeds.append(ident)
            if len(seeds) >= SEEDS:
                break
    return seeds


async def _sound(
    service: Playlists, owner: str, lib: _Library, profile: _Taste, *, local: bool
) -> list[Candidate]:
    analyzer = service.sound
    if analyzer is None:
        return []
    seeds = await anyio.to_thread.run_sync(_sound_seeds, lib, profile)
    if not seeds:
        return []
    cache = service.history.sound_cache
    found = cache.read(owner, analyzer, seeds)
    if not local:
        with contextlib.suppress(TimeoutError, SoundUnavailable):
            with anyio.fail_after(OPTIONAL_SECONDS):
                found = (await analyzer.similar(seeds, count=SOUND_SONGS))[:SOUND_SONGS]
                cache.remember(owner, analyzer, seeds, found)
    picks = []
    for rank, ident in enumerate(found[:SOUND_SONGS], 1):
        if (native := lib.by_id.get(ident)) is not None:
            c = _named(
                native.wanted["artist"],
                native.wanted["title"],
                "sound",
                1 / rank,
                "Sounds like music you enjoy",
            )
            picks.append(c)
    return picks


def _unit(values: dict[str, float]) -> dict[str, float]:
    norm = math.sqrt(sum(v * v for v in values.values())) or 1
    return {k: v / norm for k, v in values.items()}


async def _tags(
    service: Playlists,
    connection: Connection,
    profile: _Taste,
    levels: Levels,
    pool: list[Candidate],
    cache: DiscoveryCache,
) -> None:
    # One representative song per artist, plus the person's seeds, reusing the
    # source-specific tag cache and its request limits.
    facts = Facts(service, connection)
    examples: dict[str, Track] = {}
    for song in [*profile.seeds, *(c.wanted for c in pool)]:
        artist, title = song["artist"], song["title"]
        name = _artist(artist)
        if name and name not in examples and len(artist) <= 300 and len(title) <= 300:
            examples[name] = Track(id=name, artist=artist, title=title)
            if len(examples) >= TAG_SONGS:
                break
    votes = (
        {name: key("tags", name) for name in examples}
        if connection.tags_source == "musicbrainz"
        else {}
    )
    await cache.load(list(votes.values()))
    await facts.lookup_tags(
        [t for name, t in examples.items() if votes.get(name, "") not in cache.saved],
        cached_only=cache.local,
        budget=OPTIONAL_SECONDS,
        max_age=TAG_DAYS * DAY,
    )
    for name, counts in facts.artist_votes.items():
        cache.keep(votes[name], counts, TAG_DAYS)
    vectors = {name: _unit(cache.saved[k]) for name, k in votes.items() if k in cache.saved}
    for name, tags in facts.song_tags.items():
        vectors.setdefault(name, _unit({fold(tag): 1.0 for tag in tags}))
    await anyio.to_thread.run_sync(_match_tags, profile, levels, pool, vectors)


def _match_tags(
    profile: _Taste,
    levels: Levels,
    pool: list[Candidate],
    vectors: dict[str, dict[str, float]],
) -> None:
    for c in pool:
        name = _artist(c.wanted["artist"])
        if c.track is not None and c.track.genres:
            vectors.setdefault(name, _unit({fold(tag): 1.0 for tag in c.track.genres}))
    target: defaultdict[str, float] = defaultdict(float)
    for name, affinity in profile.affinity.items():
        for tag, value in vectors.get(name, {}).items():
            target[tag] += affinity * value
    for tag, factor in levels.genres.items():
        target[tag] = max(1, target[tag]) * factor if factor > 1 else target[tag] * factor
    normalized = _unit(target)
    for c in pool:
        c.tags = vectors.get(_artist(c.wanted["artist"]), {})
        c.tag = sum(value * normalized.get(tag, 0) for tag, value in c.tags.items())


def _local_choices(
    lib: _Library, profile: _Taste, loves: tuple[str, ...], listens: list[dict[str, Any]]
) -> list[Candidate]:
    result: list[Candidate] = []
    for ident in loves:
        native = lib.by_id.get(ident)
        track = native.track if native else profile.reactions.get(ident)
        if track is None:
            continue
        c = _named(track.artist, track.title, "love", 1, "You loved this in Tune your taste")
        c.loved = True
        c.track = track
        result.append(c)
    for k, item in lib.by_key.items():
        if k in profile.last:
            continue
        name = _artist(item.wanted["artist"])
        started = lib.started[item.album_id]
        if started:
            item.reason = "From an album you started"
            item.album_played = True
            item.wanted["score"] = started
        elif profile.neighbor.get(name, 0) > 0:
            item.reason = "From a similar artist in your library"
            item.wanted["score"] = profile.neighbor[name]
            if lib.weekly:
                item.seed_artist = lib.weekly.neighbors.get(name, "")
        elif profile.cold:
            item.reason = "From an artist with albums in your library"
        elif profile.affinity.get(name, 0) > 0:
            item.source = "deeper"
            item.reason = f"More from {item.wanted['artist']}"
            item.wanted["score"] = 1
        else:
            continue
        result.append(item)

    now = time.time()
    weights: defaultdict[str, float] = defaultdict(float)
    examples: dict[str, dict[str, Any]] = {}
    for play in listens:
        k = lib.key_for(play["artist"], play["title"])
        if now - profile.last.get(k, now) < FORGOTTEN_DAYS * DAY:
            continue
        weights[k] += play.get("plays", 1) * 2 ** (
            -max(0, now - play["at"]) / (DAY * HALF_LIFE_DAYS)
        )
        examples.setdefault(k, play)
    for k, at in lib.played.items():
        if k in lib.by_key and k not in examples and now - at >= FORGOTTEN_DAYS * DAY:
            weights[k] = 2 ** (-(now - at) / (DAY * HALF_LIFE_DAYS))
            examples[k] = lib.by_key[k].wanted
    for k, value in sorted(weights.items(), key=lambda x: -x[1])[:FORGOTTEN_SONGS]:
        play = examples[k]
        result.append(
            _named(
                play["artist"],
                play["title"],
                "forgotten",
                value,
                "You haven't played this in a while",
            )
        )
    return result


async def _saved_releases(service: Playlists, owner: str, hidden: Hidden) -> list[Candidate]:
    """Tune can preview an already known, fully listed new release without a search."""
    releases = service.new_releases
    if not releases or not releases.available:
        return []
    ranking = await releases.ranking(owner)
    result = []
    for album in (await releases.releases(owner))[:40]:
        rank = ranking.get(str(album.ref))
        if (
            not rank
            or not rank.artist_id
            or not album.tracks
            or album.incomplete
            or hidden.hides(album=album_id(album.ref), artists=[rank.artist_id])
        ):
            continue
        for track in searched(album.tracks[:3], by_release=False):
            if track.release != str(album.ref) or track.id in hidden.songs:
                continue
            candidate = _named(track.artist, track.title, "deeper", rank.score, rank.reason)
            candidate.track = track
            candidate.album_id = album_id(album.ref)
            candidate.artist_id = rank.artist_id
            result.append(candidate)
    return result


async def _popularity(
    listening: ListenBrainz,
    cache: DiscoveryCache,
    weekly: WeeklyArtists | None,
    pool: list[Candidate],
) -> None:
    # Prefer the strongest matches. One recording per lead keeps a long album
    # from using the budget before we get to other artists.
    songs: dict[str, tuple[str, str]] = {}
    if weekly:

        def order(c: Candidate) -> tuple[bool, float]:
            return c.weekly_lead not in weekly.mbids, -max(c.neighbor, c.similarity)

        for c in sorted(pool, key=order):
            if c.new_artist and c.new_song is not False:
                songs.setdefault(c.weekly_lead, (c.wanted["artist"], c.wanted["title"]))
                if len(songs) >= POPULARITY_SONGS:
                    break
    listeners: dict[str, int] = {}
    plays: dict[tuple[str, str], int] = {}
    # Both kinds of counts share the existing deadline. Keep partial answers.
    with anyio.move_on_after(OPTIONAL_SECONDS):
        if weekly:
            with contextlib.suppress(ListeningUnavailable):
                await cache.artist_listeners(listening, songs, weekly.mbids, listeners)
        with contextlib.suppress(ListeningUnavailable):
            await cache.popularity(
                listening,
                [(c.wanted["artist"], c.wanted["title"]) for c in pool if not c.popularity][
                    :POPULARITY_SONGS
                ],
                plays,
            )
    for c in pool:
        c.popularity = plays.get((c.wanted["artist"], c.wanted["title"]), c.popularity)
        c.listeners = listeners.get(c.weekly_lead)


async def candidates(
    service: Playlists,
    connection: Connection,
    definition: Definition,
    listens: list[dict[str, Any]],
    *,
    local: bool = False,
    playable: bool = False,
    loves: tuple[str, ...] = (),
    weekly: WeeklyArtists | None = None,
) -> list[Candidate]:
    """Build the pool before selection. A local preview never resolves names or imports listens."""
    taste = service.taste
    if definition.preset == "discover_weekly" and weekly is None:
        weekly = WeeklyArtists()
    listening = service.history.listenbrainz
    lookup = (
        listening
        if listening and listening.on and connection.similar_source != "navidrome"
        else None
    )
    if taste is None:
        if local:
            return []
        known = {_artist(song["artist"]) for song in listens}
        songs = [
            Candidate(
                song,
                "together",
                new_artist=_artist(song["artist"]) not in known,
                similarity=song["score"],
                reason=song.get("reason", ""),
            )
            for song in await service.history.candidates(
                connection, listens, influences=weekly.influences if weekly else None
            )
        ]
        if weekly:
            for listen in listens:
                weekly.remember(listen["artist"])
            for candidate in songs:
                weekly.classify(candidate)
            if lookup:
                cache = DiscoveryCache(service.repo.store)
                await _popularity(lookup, cache, weekly, songs)
                await cache.flush()
        return songs
    owner = connection.user_id
    settings = await taste.steering.settings(owner)
    stopped = settings.stop_learning
    hidden = await taste.steering.hidden(owner)
    levels = await taste.steering.levels(owner)
    if stopped:
        listens = []
    elif local:
        listens = await service.history.local_plays(connection)
    excluded = await taste.exclusions.current(owner)
    listens = await excluded.filter(listens)
    lib = await _library(
        taste,
        owner,
        hidden,
        levels,
        listens,
        settings=settings,
        excluded=excluded,
        gems=definition.preset == "hidden_gems",
        playable=local and playable,
        weekly=weekly,
    )
    profile = await anyio.to_thread.run_sync(
        _profile,
        await taste.profiles.steered(owner),
        await taste.steering.entries(owner),
        lib,
        definition,
        listens,
        levels,
        stopped,
    )
    pool: list[Candidate] = []
    if definition.preset in ("on_repeat", "rediscover", "daily_mix"):
        from shijhon.playlists.presets import played

        pool = await anyio.to_thread.run_sync(played, definition, listens, lib, profile)
        if definition.preset != "daily_mix":
            return await anyio.to_thread.run_sync(
                _enrich, lib, profile, pool, defaultdict(float), stopped
            )
    if local:
        pool.extend(await _saved_releases(service, owner, hidden))
    cache = DiscoveryCache(service.repo.store, local=local)
    depth = DEPTH[min(DEPTH, key=lambda n: abs(n - definition.unfamiliar_percent))]
    if profile.seeds:
        for song in await service.history.candidates(
            connection,
            profile.seeds,
            cache=cache,
            key_for=lib.key_for,
            influences=weekly.influences if weekly else None,
        ):
            pool.append(
                Candidate(
                    song,
                    "together",
                    similarity=song["score"],
                    support=song["support"],
                    reason=song["reason"],
                )
            )
    pool.extend(await _sound(service, owner, lib, profile, local=local))
    penalty: defaultdict[str, float] = defaultdict(float)

    async def heard_together() -> None:
        if lookup:
            with anyio.move_on_after(min(ARTIST_SECONDS, service.settings.run_seconds / 2)):
                with contextlib.suppress(ListeningUnavailable):
                    await _artists(lookup, cache, lib, profile, depth, pool)

    batch = Batch()
    async with anyio.create_task_group() as group:
        group.start_soon(heard_together)
        if definition.preset != "hidden_gems":
            seeds = [
                Seed(n, lib.names[n], lib.ids.get(n, ""), profile.examples.get(n))
                for n in sorted(profile.affinity, key=lambda n: -profile.affinity[n])
                if n in lib.names and n not in lib.down and n not in lib.hidden_artists
            ][:SEED_LIMIT]
            batch = await related(
                service,
                connection,
                seeds,
                profile.known | lib.hidden_artists | lib.down,
                depth,
                local=local,
            )
    if batch.artists or batch.songs:
        pool[:0] = await anyio.to_thread.run_sync(_recommendations, lib, profile, batch)
    pool[:0] = await anyio.to_thread.run_sync(_local_choices, lib, profile, loves, listens)
    if lookup:
        with anyio.move_on_after(OPTIONAL_SECONDS):
            near: dict[int, tuple[tuple[str, str, float], ...]] = {}
            with contextlib.suppress(ListeningUnavailable):
                await cache.together(lookup, lib.rated_down[:10], near)
            for names in near.values():
                for artist, title, score in names:
                    penalty[music_key(artist, title)] += score
    result = await anyio.to_thread.run_sync(_enrich, lib, profile, pool, penalty, stopped)
    if lookup:
        await _popularity(lookup, cache, weekly, result)
    await _tags(service, connection, profile, levels, result, cache)
    await cache.flush()
    return result


def _enrich(
    lib: _Library,
    profile: _Taste,
    pool: list[Candidate],
    penalty: defaultdict[str, float],
    stopped: bool,
) -> list[Candidate]:
    result = []
    for c in pool:
        artist, title = c.wanted["artist"], c.wanted["title"]
        if not (0 < len(artist) <= 300 and 0 < len(title) <= 300) or lib.excluded(artist, title):
            continue
        k = lib.key_for(artist, title)
        native = lib.by_id.get(c.track.id) if c.track else lib.by_key.get(k)
        if c.provider and native and native.track and not same_recording(c.wanted, native.track):
            native = None
        if native is not None:
            c.track = native.track
            c.artist_id, c.artist_ids, c.album_id = (
                native.artist_id,
                native.artist_ids,
                native.album_id,
            )
        name = _artist(artist)
        c.new_artist = name not in profile.known
        if lib.weekly:
            lib.weekly.classify(c)
        c.last_played = profile.last.get(k)
        c.new_song = None if stopped else c.last_played is None
        c.artist_id = c.artist_id or lib.ids.get(name, "")
        c.affinity = profile.affinity.get(name, 0)
        c.momentum = profile.momentum.get(name, 0)
        c.neighbor = max(c.neighbor, profile.neighbor[name])
        c.album_played = bool(lib.started[c.album_id])
        c.disliked = penalty[k]
        result.append(c)
    return result

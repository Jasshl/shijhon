# ruff: noqa: S608 -- SQL identifiers and placeholders are constants; values are bound.
"""Each person's taste profile: how much each artist matters to them now, with the evidence
behind it, stored and computed again in the background - daily, and soon after a favorite,
a rating or a steering choice changed - never on an app's request.

**Artist affinity** (``tuning.py`` holds every weight)::

    affinity = 2.0 x ln(1 + P)            plays, fading with a 90-day half-life
             + 1.0 x ln(1 + F)            favorited songs
             + 1.0 x ln(1 + K)            whole albums kept in Your library
             + 1.5 x ln(1 + favorited albums)
             + 2.0 if the artist is favorited
             + 1.0 x sign(R) x ln(1 + |R|) ratings, while rating steering is on
             - 0.5 x ln(1 + S)            skips, fading like plays

- **P**: each play of a song by the artist counts ``0.5^(age / 90 days)``, half when the
  artist is not the song's lead artist. Plays come from the play log; plays Navidrome
  counted that the log does not hold (older ones, or from apps that do not go through
  Shijhon) come from the album play counts of the account's recently played albums, each
  dated at the album's last play when that was before the log began, else at the log's
  start.
- **F**: 1 per favorited song the artist leads and 0.33 per song where they are featured;
  a song favorited on its own counts 3 times one of a bulk favoriting (a day with more than
  50 song favorites).
- **K**: albums Your library keeps whole with 3 or more songs, the artist as album artist.
- **R**: over the artist's songs, albums and the artist: 5 stars +1, 4 stars +0.5, 2 stars
  -0.5, 1 star -1; Love +1 and Not for me -0.5 (whatever the rating switch).
- **S**: definite skips 1 (probable ones 0 for now, though logged), fading with the same
  half-life; at most one per artist and day, and none for a song favorited or rated 4 or 5
  stars (skipping a song you like is mood). Only a skip of a song known never to have been
  played before counts: by the play log, else by Navidrome's play count for the song
  (``getSong``, a few a pass); until then it is kept but counts nothing. Undone ones do
  not count.

Momentum (plays fading over 14 days) is kept beside it for later phases. Favorites,
recent plays and ratings are read from Navidrome as the account with its saved sign-in
(``getStarred2``, one page of ``getAlbumList2`` by last play) and, once a week, all of its
ratings (``getArtists``, ``getAlbumList2`` by rating, every song through ``search3``):
what that read covered replaces what was kept, except a rating an app changed after it
began; a read that fails keeps the last one and is tried again within the hour. An
account without a saved sign-in Navidrome accepts gets a profile from Shijhon's own
records: the play log, its favorites as the library index knows them (all counted as
bulk), its kept albums and the ratings read before.
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, fields
from datetime import UTC, date, datetime
from typing import Any

import anyio

from shijhon.matching.normalize import featured_names, fold
from shijhon.playlists.navidrome import PLAYS_SECONDS
from shijhon.store import Store
from shijhon.taste import library
from shijhon.taste.account import (
    Account,
    NotFound,
    NotSignedIn,
    Read,
    Unavailable,
    dicts,
    people,
)
from shijhon.taste.exclusions import Excluded, Exclusions
from shijhon.taste.steering import Levels, Steering
from shijhon.taste.tuning import (
    BULK_STARS_PER_DAY,
    DAY,
    DEFINITE_SKIP,
    FEATURED_FAVORITE,
    GUEST_PLAY,
    HALF_LIFE_DAYS,
    HAND_FAVORITE,
    LOVE,
    MOMENTUM_HALF_LIFE_DAYS,
    NOT_FOR_ME,
    PLAYS_KEEP_DAYS,
    PROBABLE_SKIP,
    PROFILE_SECONDS,
    RATING_VALUE,
    RATINGS_PAGES,
    RATINGS_SECONDS,
    SKIP_HISTORY_READS,
    SKIP_LIKED_RATING,
    SKIPS_KEEP_DAYS,
    SOON_SECONDS,
    W_FAVORITE_ALBUM,
    W_FAVORITE_ARTIST,
    W_FAVORITE_SONG,
    W_KEPT_ALBUM,
    W_PLAY,
    W_RATING,
    W_SKIP,
)

log = logging.getLogger(__name__)

FIRST_SECONDS = 180.0  # after a start: startup work and the first requests go first
LOOK_SECONDS = 300.0  # how often profiles due are looked for
RETRY_SECONDS = 3600.0  # after Navidrome did not answer for the account
RECENT_ALBUMS = 500  # one page of the account's albums by last play
PAGE = 500  # songs or albums per page of the ratings read
ALBUM_PAGES = 20


@dataclass
class ArtistTaste:
    """One artist in a person's profile: the affinity and the evidence behind it."""

    artist_id: str
    name: str
    affinity: float = 0.0
    plays: float = 0.0  # fading plays (P)
    momentum: float = 0.0  # plays fading over two weeks
    play_count: int = 0  # plays where the artist leads
    guest_count: int = 0  # plays where the artist is a guest
    last_played: float | None = None
    favorites: float = 0.0  # the favorited-song weight (F)
    hand_favorites: int = 0
    bulk_favorites: int = 0
    featured_favorites: int = 0  # of both, those where the artist is featured
    kept_albums: int = 0  # K
    favorite_albums: int = 0
    favorite: bool = False  # the artist is favorited
    rating: float = 0.0  # R
    skips: float = 0.0  # S
    reason: str = ""


COLUMNS = [f.name for f in fields(ArtistTaste)]


@dataclass(frozen=True)
class Status:
    computed_at: float | None
    due_at: float
    state: str  # "", "sign_in", "unavailable"
    ratings_at: float | None
    ratings_first: float | None


@dataclass
class _Evidence:
    """What a computation gathered, per artist."""

    artists: dict[str, ArtistTaste] = field(default_factory=dict)
    liked_songs: set[str] = field(default_factory=set)  # favorites and active high ratings

    def of(self, ident: str, name: str = "") -> ArtistTaste:
        found = self.artists.get(ident)
        if found is None:
            found = self.artists[ident] = ArtistTaste(ident, name or ident)
        elif name and found.name == ident:
            found.name = name
        return found


def affinity(a: ArtistTaste) -> float:
    rating = math.copysign(math.log1p(abs(a.rating)), a.rating) if a.rating else 0.0
    return (
        W_PLAY * math.log1p(a.plays)
        + W_FAVORITE_SONG * math.log1p(a.favorites)
        + W_KEPT_ALBUM * math.log1p(a.kept_albums)
        + W_FAVORITE_ALBUM * math.log1p(a.favorite_albums)
        + (W_FAVORITE_ARTIST if a.favorite else 0.0)
        + W_RATING * rating
        - W_SKIP * math.log1p(a.skips)
    )


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def reason(a: ArtistTaste, today: date) -> str:
    """The evidence in one plain line: "you played Mira Quill 12 times (3 as a guest), last
    5 days ago; 2 songs favorited by hand; 3 albums in the library"."""
    bits: list[str] = []
    raw = a.play_count + a.guest_count
    if raw and a.last_played is not None:
        last = datetime.fromtimestamp(a.last_played, UTC).date()
        days = (today - last).days
        when = (
            "today"
            if days <= 0
            else "yesterday"
            if days == 1
            else f"{days} days ago"
            if days < 60
            else f"in {last:%B}"
        )
        guests = (
            f" ({a.guest_count} as a guest)"
            if a.guest_count and a.play_count
            else " (as a guest)"
            if a.guest_count
            else ""
        )
        bits.append(f"you played {a.name} {_plural(raw, 'time')}{guests}, last {when}")
    if a.hand_favorites:
        bits.append(f"{_plural(a.hand_favorites, 'song')} favorited by hand")
    if a.bulk_favorites:
        featured = min(a.featured_favorites, a.bulk_favorites)
        if featured and featured < a.bulk_favorites:
            bits.append(f"{a.bulk_favorites} favorited songs ({featured} featured)")
        elif featured:
            bits.append(f"{_plural(a.bulk_favorites, 'favorited song')} where {a.name} is featured")
        else:
            bits.append(f"{_plural(a.bulk_favorites, 'favorited song')} where {a.name} leads")
    if a.favorite_albums:
        bits.append(f"{_plural(a.favorite_albums, 'favorited album')}")
    if a.kept_albums:
        bits.append(f"{_plural(a.kept_albums, 'album')} in the library")
    if a.favorite:
        bits.append("favorited artist")
    if a.rating > 0:
        bits.append("rated highly")
    elif a.rating < 0:
        bits.append("rated low")
    if a.skips >= 1:
        bits.append("often skipped")
    if not raw:
        bits.append("no plays")
    return "; ".join(bits)


def _when(value: Any) -> float | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _rating(entry: Mapping[str, Any]) -> int:
    value = entry.get("userRating")
    return value if isinstance(value, int) and 1 <= value <= 5 else 0


@dataclass
class _Read:
    """A read of all the account's ratings: what it found (1-5), the kinds it read to the
    end and each item it saw."""

    ratings: dict[tuple[str, str], int] = field(default_factory=dict)
    complete: set[str] = field(default_factory=set)
    items: set[tuple[str, str]] = field(default_factory=set)

    def saw(self, kind: str, ident: str, rating: int) -> None:
        self.items.add((kind, ident))
        if rating:
            self.ratings[(kind, ident)] = rating

    def covers(self, key: tuple[str, str]) -> bool:
        return key[0] in self.complete or key in self.items


class TasteProfiles:
    def __init__(
        self,
        store: Store,
        steering: Steering,
        library_id: str,
        account: Account | None = None,
        *,
        clock: Callable[[], float] = time.time,
        stopping: Callable[[], bool] = lambda: False,
    ) -> None:
        self.store = store
        self.steering = steering
        self.exclusions = Exclusions(store, library_id, clock, self._exclusions_changed)
        steering.library_id = library_id
        self.library_id = library_id
        self.account = account
        self.clock = clock
        self.stopping = stopping
        self._wake = anyio.Event()
        self._soon: set[str] = set()
        self._locks: dict[str, anyio.Lock] = {}
        self.computed = 0  # observable in tests: profiles computed

    # --- scheduling -------------------------------------------------------------------

    async def _exclusions_changed(self, owner: str) -> None:
        self.soon(owner)
        if self.steering.follows_changed:
            await self.steering.follows_changed(owner)

    def soon(self, owner: str) -> None:
        """Something the profile rests on changed (a favorite, a rating, steering): it is
        computed again within ``SOON_SECONDS``. Never waits."""
        self._soon.add(owner)
        self._wake.set()

    async def run(self) -> None:
        with anyio.move_on_after(FIRST_SECONDS):
            await self._wake.wait()
        while not self.stopping():
            self._wake = anyio.Event()
            wait = LOOK_SECONDS
            try:
                wait = await self.compute_due()
            except Exception as exc:
                log.warning("taste: the profiles were not computed: %s", type(exc).__name__)
            with anyio.move_on_after(max(1.0, min(LOOK_SECONDS, wait))):
                await self._wake.wait()

    async def compute_due(self) -> float:
        """Compute every profile that is due, one at a time; seconds until the next one."""
        now = self.clock()
        soon, self._soon = self._soon, set()
        # Everyone Shijhon has a record of gets a profile (not an account the sweep removed),
        # listed before the short transaction that adds them.
        rows = await self.store.fetchall(
            "SELECT owner_id FROM (SELECT DISTINCT owner_id FROM taste_plays"
            " UNION SELECT DISTINCT owner_id FROM taste_now_playing"
            " UNION SELECT owner_id FROM taste_steering"
            " UNION SELECT owner_id FROM taste_settings"
            " UNION SELECT owner_id FROM new_release_accounts"
            " UNION SELECT id FROM playlist_owners)"
            " WHERE owner_id NOT IN (SELECT owner_id FROM taste_profiles)"
            " AND owner_id NOT IN (SELECT owner_id FROM taste_removed)"
        )
        async with self.store.transaction() as db:
            cursor = await db.execute("SELECT owner_id FROM taste_removed")
            removed = {str(r[0]) for r in await cursor.fetchall()}
            await db.executemany(
                "INSERT OR IGNORE INTO taste_profiles (owner_id, due_at) VALUES (?, 0)",
                [(str(r[0]),) for r in rows if r[0] not in removed],
            )
            await db.executemany(
                "INSERT INTO taste_profiles (owner_id, due_at) VALUES (?, ?)"
                " ON CONFLICT (owner_id) DO UPDATE SET due_at = MIN(due_at, excluded.due_at)",
                [(owner, now + SOON_SECONDS) for owner in soon - removed],
            )
        rows = await self.store.fetchall(
            "SELECT owner_id FROM taste_profiles WHERE due_at <= ? ORDER BY due_at", [now]
        )
        for row in rows:
            if self.stopping():
                break
            owner = str(row["owner_id"])
            try:
                await self._due(owner)
            except Exception as exc:  # this one later; the others go on
                log.warning("taste: a profile was not computed: %s", type(exc).__name__)
                await self._next(owner, self.clock() + RETRY_SECONDS)
        upcoming = await self.store.fetchone("SELECT MIN(due_at) AS at FROM taste_profiles")
        at = upcoming["at"] if upcoming is not None else None
        return LOOK_SECONDS if at is None else max(0.0, float(at) - self.clock())

    async def _due(self, owner: str) -> None:
        read: Read | None = None
        state = ""
        if self.account is not None:
            try:
                read = await self.account(owner)
            except NotSignedIn:
                state = "sign_in"
            except Unavailable:
                await self._next(owner, self.clock() + RETRY_SECONDS, "unavailable")
                return
        else:
            state = "sign_in"
        try:
            await self.compute(owner, read, state=state)
        except NotSignedIn:
            await self.compute(owner, None, state="sign_in")
        except Unavailable:
            await self._next(owner, self.clock() + RETRY_SECONDS, "unavailable")

    async def _next(self, owner: str, at: float, state: str | None = None) -> None:
        await self.store.execute(
            "UPDATE taste_profiles SET due_at=?, state=COALESCE(?, state) WHERE owner_id=?",
            [at, state, owner],
        )

    async def refresh(
        self, owner: str, read: Read, *, max_age: float = PROFILE_SECONDS / 2
    ) -> None:
        """The person's profile, computed now with ``read`` unless one read from Navidrome
        is recent enough. Navidrome's refusal or silence is raised (``NotSignedIn``,
        ``Unavailable``) and nothing is changed."""
        status = await self.status(owner)
        if (
            status is not None
            and status.computed_at is not None
            and status.state == ""
            and self.clock() - status.computed_at < max_age
        ):
            return
        await self.compute(owner, read)

    # --- the computation --------------------------------------------------------------

    async def compute(
        self, owner: str, read: Read | None, *, state: str = ""
    ) -> dict[str, ArtistTaste]:
        """Compute and store the person's profile. With ``read``, Navidrome is asked as the
        account; its refusal or silence is raised before anything is written."""
        lock = self._locks.setdefault(owner, anyio.Lock())
        async with lock:
            return await self._compute(owner, read, state)

    async def _compute(self, owner: str, read: Read | None, state: str) -> dict[str, ArtistTaste]:
        now = self.clock()
        today = datetime.fromtimestamp(now, UTC).date()
        evidence = _Evidence()
        stopped = self.steering.stopped(owner)
        excluded = await self.exclusions.current(owner)
        status = await self.status(owner)
        starred: dict[str, Any] | None = None
        recent: list[dict[str, Any]] = []
        ratings: _Read | None = None
        retry = False
        if read is not None:
            answer = await read("getStarred2", [("musicFolderId", self.library_id)])
            found = answer.get("starred2")
            starred = found if isinstance(found, dict) else {}
            if not stopped:
                answer = await read(
                    "getAlbumList2",
                    [
                        ("type", "recent"),
                        ("size", str(RECENT_ALBUMS)),
                        ("musicFolderId", self.library_id),
                    ],
                )
                listed = answer.get("albumList2")
                recent = dicts(listed.get("album") if isinstance(listed, dict) else None)
            if (
                status is None
                or status.ratings_at is None
                or now - status.ratings_at >= RATINGS_SECONDS
            ):
                try:
                    ratings = await self._read_ratings(read)
                except Unavailable as exc:
                    # The last ratings stay; only this read is tried again soon.
                    log.info("taste: the ratings were not read: %s", type(exc).__name__)
                    retry = True
        # Favorites: Navidrome's, else as the library index knows them.
        if starred is not None:
            seen = self._favorites(evidence, starred)
        else:
            seen = await self._local_favorites(owner, evidence)
        if not await self._keep_ratings(owner, now, ratings, seen):
            return {}
        if not stopped:
            if read is not None:
                await self._skip_histories(owner, read, excluded)
            await self._plays(owner, now, evidence, recent, excluded, read)
        for artists in (await library.kept_whole(self.store, owner, self.library_id)).values():
            for ident, name in artists:
                evidence.of(ident, name).kept_albums += 1
        settings = await self.steering.settings(owner)
        if settings.rating_steering:
            await self._ratings(owner, evidence, settings.earlier_ratings)
        await self._reactions(owner, evidence)
        if not stopped:
            await self._skips(owner, now, evidence, excluded)
        for artist in evidence.artists.values():
            artist.affinity = round(affinity(artist), 4)
            artist.reason = reason(artist, today)
        if not await self._store(
            owner, now, state, evidence.artists, retry=retry, stopped=stopped, excluded=excluded
        ):
            return {}
        await self.steering.refresh(owner)
        self.computed += 1
        log.info(
            "taste: a profile computed: %d artists%s",
            len(evidence.artists),
            "" if read is not None else " (from Shijhon's own records)",
        )
        return evidence.artists

    def _favorites(
        self, evidence: _Evidence, starred: dict[str, Any]
    ) -> dict[tuple[str, str], int]:
        """Favorites from Navidrome's answer, and the ratings its entries carry."""
        rated: dict[tuple[str, str], int] = {}
        songs = dicts(starred.get("song"))
        days = Counter(
            datetime.fromtimestamp(at, UTC).date()
            for entry in songs
            if (at := _when(entry.get("starred"))) is not None
        )
        bulk = {day for day, count in days.items() if count > BULK_STARS_PER_DAY}
        for entry in songs:
            artists = people(entry)
            if not artists:
                continue
            lead = str(entry.get("artistId") or artists[0][0])
            evidence.liked_songs.add(str(entry.get("id", "")))
            at = _when(entry.get("starred"))
            hand = at is not None and datetime.fromtimestamp(at, UTC).date() not in bulk
            for ident, name in artists:
                artist = evidence.of(ident, name)
                leads = ident == lead
                artist.favorites += (1.0 if leads else FEATURED_FAVORITE) * (
                    HAND_FAVORITE if hand else 1.0
                )
                if hand:
                    artist.hand_favorites += 1
                else:
                    artist.bulk_favorites += 1
                if not leads:
                    artist.featured_favorites += 1
            if rating := _rating(entry):
                rated[("song", str(entry.get("id", "")))] = rating
        for entry in dicts(starred.get("album")):
            for ident, name in people(entry):
                evidence.of(ident, name).favorite_albums += 1
            if rating := _rating(entry):
                rated[("album", str(entry.get("id", "")))] = rating
        for entry in dicts(starred.get("artist")):
            if entry.get("id") and entry.get("name"):
                evidence.of(str(entry["id"]), str(entry["name"])).favorite = True
                if rating := _rating(entry):
                    rated[("artist", str(entry["id"]))] = rating
        return {key: value for key, value in rated.items() if key[1]}

    async def _local_favorites(self, owner: str, evidence: _Evidence) -> dict[tuple[str, str], int]:
        """Favorites as the library index knows them, without dates: each counted as bulk."""
        rows = await self.store.fetchall(
            "SELECT kind, item_id FROM collection_favorites WHERE owner_id=? AND library_id=?",
            [owner, self.library_id],
        )
        songs = await library.songs(
            self.store, self.library_id, [str(r["item_id"]) for r in rows if r["kind"] == "song"]
        )
        albums = await library.album_artists(
            self.store, self.library_id, [str(r["item_id"]) for r in rows if r["kind"] == "album"]
        )
        evidence.liked_songs.update(songs)
        for song in songs.values():
            for ident, name in song.artists:
                artist = evidence.of(ident, name)
                leads = ident == song.lead
                artist.favorites += 1.0 if leads else FEATURED_FAVORITE
                artist.bulk_favorites += 1
                if not leads:
                    artist.featured_favorites += 1
        for artists in albums.values():
            for ident, name in artists:
                evidence.of(ident, name).favorite_albums += 1
        stars = await self.store.fetchall(
            "SELECT artist_id, json_extract(entry, '$.name') AS name FROM collection_artist_stars"
            " WHERE owner_id=? AND library_id=?",
            [owner, self.library_id],
        )
        for row in stars:
            evidence.of(str(row["artist_id"]), str(row["name"] or "")).favorite = True
        return {}

    async def _read_ratings(self, read: Read) -> _Read:
        """All of the account's ratings: its artists, its albums by rating, and its songs
        page by page (``search3`` with an empty query lists every song), with what the read
        covered: a kind it read to the end, and each item it saw (``_Read``)."""
        found = _Read()
        try:
            answer = await read("getArtists", [("musicFolderId", self.library_id)])
        except NotFound:
            answer = {}  # (Navidrome's answer for a library without artists)
        listed = answer.get("artists")
        # Only album artists are listed: each listed one is covered, the others are not.
        for index in dicts(listed.get("index") if isinstance(listed, dict) else None):
            for artist in dicts(index.get("artist")):
                if artist.get("id"):
                    found.saw("artist", str(artist["id"]), _rating(artist))
        for page in range(ALBUM_PAGES):
            answer = await read(
                "getAlbumList2",
                [
                    ("type", "highest"),
                    ("size", str(PAGE)),
                    ("offset", str(page * PAGE)),
                    ("musicFolderId", self.library_id),
                ],
            )
            listed = answer.get("albumList2")
            albums = [a for a in dicts(listed.get("album") if isinstance(listed, dict) else None)]
            for album in albums:
                if album.get("id"):
                    found.saw("album", str(album["id"]), _rating(album))
            # Rated albums come first: an unrated one, or the end, means all were read.
            if len(albums) < PAGE or any(not _rating(a) for a in albums):
                found.complete.add("album")
                break
        for page in range(RATINGS_PAGES):
            answer = await read(
                "search3",
                [
                    ("query", ""),
                    ("artistCount", "0"),
                    ("albumCount", "0"),
                    ("songCount", str(PAGE)),
                    ("songOffset", str(page * PAGE)),
                    ("musicFolderId", self.library_id),
                ],
            )
            listed = answer.get("searchResult3")
            songs = dicts(listed.get("song") if isinstance(listed, dict) else None)
            for song in songs:
                if song.get("id"):
                    found.saw("song", str(song["id"]), _rating(song))
            if len(songs) < PAGE:
                found.complete.add("song")
                break
        return found

    async def _keep_ratings(
        self,
        owner: str,
        started: float,
        read: _Read | None,
        seen: Mapping[tuple[str, str], int],
    ) -> bool:
        """The ratings as just read (the read began at ``started``). What a read covered
        replaces what was kept (each rating keeps when it was first seen); a rating or a
        clear an app made through Shijhon after the read began stays as the app left it.
        The ratings the favorites carry are added either way."""
        async with self.store.transaction() as db:
            cursor = await db.execute("SELECT 1 FROM taste_removed WHERE owner_id=?", [owner])
            if await cursor.fetchone() is not None:
                return False  # removed while awaiting Navidrome's answer
            cursor = await db.execute(
                "SELECT kind, item_id, changed_at FROM taste_ratings WHERE owner_id=?", [owner]
            )
            newer = set()
            gone = []
            for row in await cursor.fetchall():
                key = (str(row[0]), str(row[1]))
                if float(row[2]) >= started:
                    newer.add(key)
                elif read is not None and key not in read.ratings and read.covers(key):
                    gone.append((owner, *key))
            await db.executemany(
                "DELETE FROM taste_ratings WHERE owner_id=? AND kind=? AND item_id=?", gone
            )
            if read is not None:
                await db.execute(
                    "UPDATE taste_profiles SET ratings_at=?,"
                    " ratings_first=COALESCE(ratings_first, ?) WHERE owner_id=?",
                    [started, started, owner],
                )
                await db.execute(
                    "INSERT OR IGNORE INTO taste_profiles (owner_id, ratings_at, ratings_first)"
                    " VALUES (?, ?, ?)",
                    [owner, started, started],
                )
            values = {**(read.ratings if read is not None else {}), **seen}
            # Only an unchanged rating can still be one of the original ratings.
            await db.executemany(
                "INSERT INTO taste_ratings (owner_id, kind, item_id, rating, first_seen)"
                " VALUES (?, ?, ?, ?, ?) ON CONFLICT (owner_id, kind, item_id)"
                " DO UPDATE SET rating = excluded.rating, first_seen = CASE"
                " WHEN taste_ratings.rating <> excluded.rating THEN excluded.first_seen"
                " ELSE taste_ratings.first_seen END",
                [(owner, k, i, r, started) for (k, i), r in values.items() if (k, i) not in newer],
            )
        return True

    async def _skip_histories(self, owner: str, read: Read, excluded: Excluded) -> None:
        """Whether each skipped song had been played before the skip, for a few skips a
        pass: Navidrome's play count for the song less the plays the log has from the skip
        on. One Navidrome cannot answer for waits for the next pass."""
        rows = await self.store.fetchall(
            "SELECT app, started_at, song_id FROM taste_skips WHERE owner_id=? AND undone=0"
            " AND history='unknown' AND kind='definite'"
            " AND song_id NOT IN (SELECT value FROM json_each(?)) ORDER BY started_at DESC LIMIT ?",
            [owner, json.dumps(sorted(excluded.songs)), SKIP_HISTORY_READS],
        )
        known: list[tuple[str, str, str, float]] = []
        for app, at, song in ((str(r[0]), float(r[1]), str(r[2])) for r in rows):
            try:
                answer = await read("getSong", [("id", song)])
            except NotFound:
                known.append(("played", owner, app, at))  # gone: it counts nothing anyway
                continue
            except Unavailable:
                break
            entry = answer.get("song")
            count = entry.get("playCount") if isinstance(entry, dict) else None
            if not isinstance(count, int):
                continue
            later = await self.store.fetchone(
                "SELECT COUNT(*) AS n FROM taste_plays WHERE owner_id=? AND song_id=?"
                " AND played_at >= ?",
                [owner, song, at],
            )
            before = count - int(later["n"] if later is not None else 0)
            known.append(("played" if before > 0 else "unplayed", owner, app, at))
        if known:
            async with self.store.transaction() as db:
                await db.executemany(
                    "UPDATE taste_skips SET history=? WHERE owner_id=? AND app=? AND started_at=?",
                    known,
                )

    async def _plays(
        self,
        owner: str,
        now: float,
        evidence: _Evidence,
        recent: Iterable[dict[str, Any]],
        excluded: Excluded,
        read: Read | None,
    ) -> None:
        rows = await self.store.fetchall(
            "SELECT song_id, played_at FROM taste_plays WHERE owner_id=? AND played_at >= ?"
            " AND song_id NOT IN (SELECT value FROM json_each(?))",
            [owner, now - PLAYS_KEEP_DAYS * DAY, json.dumps(sorted(excluded.songs))],
        )
        songs = await library.songs(self.store, self.library_id, {str(r[0]) for r in rows})
        logged: Counter[str] = Counter()
        logged_songs: Counter[str] = Counter()

        def play(artists: Iterable[tuple[str, str]], lead: str, at: float, count: int) -> None:
            age = max(0.0, (now - at) / DAY)
            fading = 0.5 ** (age / HALF_LIFE_DAYS)
            recent = 0.5 ** (age / MOMENTUM_HALF_LIFE_DAYS)
            for ident, name in artists:
                artist = evidence.of(ident, name)
                weight = 1.0 if ident == lead else GUEST_PLAY
                artist.plays += count * weight * fading
                artist.momentum += count * weight * recent
                if ident == lead:
                    artist.play_count += count
                else:
                    artist.guest_count += count
                artist.last_played = max(artist.last_played or 0.0, at)

        for row in rows:
            song = songs.get(str(row[0]))
            if song is None:
                continue  # a song the library no longer has
            at = float(row[1])
            play(song.artists, song.lead, at, 1)
            logged[song.album_id] += 1
            logged_songs[song.song_id] += 1
        # What Navidrome counted beyond the log, by album: dated at the album's last play
        # when that was before the log began, else at the log's start (no later).
        start = min((float(r[1]) for r in rows), default=None)
        deadline = anyio.current_time() + PLAYS_SECONDS
        for album in recent:
            count = album.get("playCount")
            last = _when(album.get("played"))
            ident = str(album.get("id", ""))
            if not isinstance(count, int) or count <= 0 or last is None or not ident:
                continue
            if ident in excluded.albums:
                # The album total mixes included and excluded songs. Use only
                # identifiable song totals, retaining logged plays on any failure.
                if read is None or anyio.current_time() >= deadline:
                    continue
                try:
                    with anyio.fail_after(max(0.0, deadline - anyio.current_time())):
                        detail = (await read("getAlbum", [("id", ident)])).get("album")
                except (TimeoutError, Unavailable):
                    continue
                if not isinstance(detail, dict) or detail.get("id") != ident:
                    continue
                for entry in dicts(detail.get("song")):
                    song_id = entry.get("id")
                    total = entry.get("playCount")
                    played = _when(entry.get("played"))
                    if (
                        not song_id
                        or song_id in excluded.songs
                        or not isinstance(total, int)
                        or played is None
                    ):
                        continue
                    extra = total - logged_songs[song_id]
                    singers = people(entry)
                    if extra > 0 and singers:
                        first = str(entry.get("artistId") or singers[0][0])
                        play(singers, first, min(played, start) if start else played, extra)
                continue
            extra = count - logged.get(ident, 0)
            if extra <= 0:
                continue
            artists = people(album)
            if not artists:
                continue
            lead = str(album.get("artistId") or artists[0][0])
            play(artists, lead, last if start is None else min(last, start), extra)

    async def _ratings(self, owner: str, evidence: _Evidence, earlier: bool) -> None:
        rows = await self.store.fetchall(
            "SELECT r.kind, r.item_id, r.rating FROM taste_ratings r LEFT JOIN taste_profiles p"
            " ON p.owner_id = r.owner_id WHERE r.owner_id=? AND r.rating > 0"
            " AND (? OR r.rating <> 1 OR r.first_seen > COALESCE(p.ratings_first, -1))",
            [owner, int(earlier)],
        )
        by_kind: dict[str, dict[str, int]] = defaultdict(dict)
        for row in rows:
            by_kind[str(row["kind"])][str(row["item_id"])] = int(row["rating"])
        songs = await library.songs(self.store, self.library_id, by_kind["song"])
        albums = await library.album_artists(self.store, self.library_id, by_kind["album"])
        for ident, rating in by_kind["song"].items():
            if rating >= SKIP_LIKED_RATING:
                evidence.liked_songs.add(ident)
            for artist, name in songs[ident].artists if ident in songs else ():
                evidence.of(artist, name).rating += RATING_VALUE[rating]
        for ident, rating in by_kind["album"].items():
            for artist, name in albums.get(ident, ()):
                evidence.of(artist, name).rating += RATING_VALUE[rating]
        for ident, rating in by_kind["artist"].items():
            if ident in evidence.artists or RATING_VALUE[rating]:
                evidence.of(ident).rating += RATING_VALUE[rating]

    async def _reactions(self, owner: str, evidence: _Evidence) -> None:
        """Tune your taste: Love and Not for me, for the song's artist."""
        rows = await self.store.fetchall(
            "SELECT action, item_id, artist_id, json_extract(track, '$.artist') AS credit"
            " FROM taste_steering WHERE owner_id=?"
            " AND undone_at IS NULL AND action IN ('love', 'not_for_me')",
            [owner],
        )
        links = await library.song_links(
            self.store.fetchall, (r["item_id"] for r in rows if r["item_id"].startswith("sh.tr."))
        )
        songs = await library.songs(
            self.store, self.library_id, [links.get(r["item_id"], r["item_id"]) for r in rows]
        )
        pending: list[tuple[str, str, float]] = []
        for row in rows:
            song = songs.get(links.get(row["item_id"], row["item_id"]), _NO_SONG)
            artist = str(row["artist_id"]) or song.lead
            if artist.startswith("name:") and song.lead:
                artist = song.lead
            name = dict(song.artists).get(artist, "")
            if row["credit"] and not name:
                name = (featured_names(row["credit"]) or [row["credit"]])[0]
                if not artist and fold(name):
                    artist = "name:" + fold(name)
            value = LOVE if row["action"] == "love" else NOT_FOR_ME
            if artist.startswith("name:"):
                pending.append((artist, name, value))
            elif artist:
                evidence.of(artist, name).rating += value
        if pending:
            aliases = library.artist_aliases(
                (artist.artist_id, artist.name) for artist in evidence.artists.values()
            )
            for key, name, value in pending:
                evidence.of(aliases.get(key) or key, name).rating += value

    async def _skips(self, owner: str, now: float, evidence: _Evidence, excluded: Excluded) -> None:
        rows = await self.store.fetchall(
            "SELECT song_id, started_at, kind FROM taste_skips WHERE owner_id=? AND undone=0"
            " AND history='unplayed' AND started_at >= ?"
            " AND song_id NOT IN (SELECT value FROM json_each(?))",
            [owner, now - SKIPS_KEEP_DAYS * DAY, json.dumps(sorted(excluded.songs))],
        )
        if not rows:
            return
        songs = await library.songs(self.store, self.library_id, {str(r[0]) for r in rows})
        # What the person likes is not held against an artist: a song played before the
        # skip, favorited or rated well.
        first_plays = {
            str(r[0]): float(r[1])
            for r in await self.store.fetchall(
                "SELECT song_id, MIN(played_at) FROM taste_plays WHERE owner_id=? GROUP BY song_id",
                [owner],
            )
        }
        # At most one skip per artist and day: the day's largest.
        days: dict[tuple[str, date], tuple[str, float]] = {}
        for row in rows:
            ident, at = str(row[0]), float(row[1])
            song = songs.get(ident)
            if song is None or ident in evidence.liked_songs:
                continue
            if first_plays.get(ident, at) < at:
                continue
            fading = 0.5 ** (max(0.0, (now - at) / DAY) / HALF_LIFE_DAYS)
            value = (DEFINITE_SKIP if row[2] == "definite" else PROBABLE_SKIP) * fading
            if value <= 0:
                continue
            day = datetime.fromtimestamp(at, UTC).date()
            for artist, name in song.artists:
                if artist not in evidence.artists and artist != song.lead:
                    continue
                weighted = value * (1.0 if artist == song.lead else GUEST_PLAY)
                if weighted > days.get((artist, day), ("", 0.0))[1]:
                    days[(artist, day)] = (name, weighted)
        for (artist, _), (name, value) in days.items():
            evidence.of(artist, name).skips += value

    async def _store(
        self,
        owner: str,
        now: float,
        state: str,
        artists: Mapping[str, ArtistTaste],
        *,
        retry: bool = False,
        stopped: bool,
        excluded: Excluded,
    ) -> bool:
        marks = ",".join("?" * len(COLUMNS))
        due = now + (RETRY_SECONDS if retry else PROFILE_SECONDS)
        async with self.store.transaction() as db:
            cursor = await db.execute("SELECT 1 FROM taste_removed WHERE owner_id=?", [owner])
            if await cursor.fetchone() is not None:
                return False  # removed by the sweep while this was computed
            tokens = await db.execute_fetchall(
                "SELECT token FROM taste_exclusions WHERE owner_id=?", [owner]
            )
            if {r[0] for r in tokens} != excluded.tokens:
                return False  # an exclusion changed during the native reads
            if stopped != self.steering.stopped(owner):
                return False  # the previous inputs no longer apply
            await db.execute("DELETE FROM taste_artists WHERE owner_id=?", [owner])
            await db.executemany(
                f"INSERT INTO taste_artists (owner_id, {', '.join(COLUMNS)}) VALUES (?, {marks})",
                [
                    (owner, *(int(v) if isinstance(v, bool) else v for v in _values(a)))
                    for a in artists.values()
                ],
            )
            await db.execute(
                "INSERT INTO taste_profiles (owner_id, computed_at, due_at, state)"
                " VALUES (?, ?, ?, ?) ON CONFLICT (owner_id) DO UPDATE SET"
                " computed_at=excluded.computed_at, due_at=excluded.due_at, state=excluded.state",
                [owner, now, due, state],
            )

        return True

    # --- what later phases read -------------------------------------------------------

    async def status(self, owner: str) -> Status | None:
        row = await self.store.fetchone("SELECT * FROM taste_profiles WHERE owner_id=?", [owner])
        if row is None:
            return None

        def num(key: str) -> float | None:
            return float(row[key]) if row[key] is not None else None

        return Status(
            num("computed_at"),
            float(row["due_at"]),
            str(row["state"]),
            num("ratings_at"),
            num("ratings_first"),
        )

    async def artists(
        self, owner: str, *, limit: int | None = None, at_least: float | None = None
    ) -> list[ArtistTaste]:
        """The person's artists as last computed, the strongest first."""
        sql = f"SELECT {', '.join(COLUMNS)} FROM taste_artists WHERE owner_id=?"
        params: list[Any] = [owner]
        if at_least is not None:
            sql += " AND affinity >= ?"
            params.append(at_least)
        sql += " ORDER BY affinity DESC, name COLLATE NOCASE, artist_id"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return [_artist(row) for row in await self.store.fetchall(sql, params)]

    async def log_days(self, owner: str) -> float:
        """How many days back the person's play log reaches (0: none yet): what reads plays
        blends it with Navidrome's play counts and last plays for what it does not hold, as
        the profile does."""
        if self.steering.stopped(owner):
            return 0.0
        row = await self.store.fetchone(
            "SELECT MIN(played_at) AS first FROM taste_plays WHERE owner_id=?", [owner]
        )
        first = row["first"] if row is not None else None
        return 0.0 if first is None else max(0.0, (self.clock() - float(first)) / DAY)

    async def artist(self, owner: str, artist_id: str) -> ArtistTaste | None:
        row = await self.store.fetchone(
            f"SELECT {', '.join(COLUMNS)} FROM taste_artists WHERE owner_id=? AND artist_id=?",
            [owner, artist_id],
        )
        return _artist(row) if row is not None else None

    async def steered(
        self, owner: str, *, limit: int | None = None, levels: Levels | None = None
    ) -> list[tuple[ArtistTaste, float]]:
        """The person's artists with their affinity as suggestions should use it: boosted or
        turned off (``Steering.levels``), hidden ones left out; the strongest first."""
        levels = levels or await self.steering.levels(owner)
        hidden = await self.steering.hidden(owner)
        found = []
        listed = await self.artists(owner)
        known = {artist.artist_id for artist in listed}
        # A boosted artist without any evidence yet still counts (Tune's first choices).
        for entry in await self.steering.entries(owner):
            if entry.item_id in levels.aliases:
                continue
            if entry.action == "boost" and entry.kind == "artist" and entry.item_id not in known:
                listed.append(ArtistTaste(entry.item_id, entry.name or entry.item_id))
                known.add(entry.item_id)
        for artist in listed:
            name = fold(artist.name)
            if artist.artist_id in hidden.artists or name in hidden.artist_names:
                continue
            value = levels.affinity(artist.artist_id, artist.name, artist.affinity)
            found.append((artist, value))
        found.sort(key=lambda f: -f[1])
        return found[:limit] if limit is not None else found


_NO_SONG = library.Song("", "", (), (), 0.0, ())


def _values(a: ArtistTaste) -> list[Any]:
    return [getattr(a, name) for name in COLUMNS]


def _artist(row: Any) -> ArtistTaste:
    values = {name: row[name] for name in COLUMNS}
    values["favorite"] = bool(values["favorite"])
    return ArtistTaste(**values)

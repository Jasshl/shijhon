# ruff: noqa: S608 -- SQL identifiers and placeholders are constants; values are bound.
"""How each person steers suggestions, each entry with where it came from (an app, the
dashboard, an agent) and Undo:

- **Hide** a song, an album or an artist: never suggested.
- **Boost** or **Less** an artist or a genre (genres are experimental): suggested more,
  or much less and no longer a starting point. Less is soft; Hide and one star are the
  "never".
- **Love** and **Not for me** on a song (Tune your taste): Love counts like five stars for
  its artist; Not for me hides the song from suggestions and makes its artist a little
  rarer. Neither writes a rating, and neither adds anything to the library.
- **Rating steering**, one switch per person, on by default: one star on a song, an album or
  an artist means never suggested; four and five stars mean more (the profile's ratings).
  Ratings given before Shijhon first read them count from the first day; a second switch
  (``earlier_ratings``) is their Undo.

Undo marks an entry undone (who undid it stays recorded); doing it again is a new entry.
Boost and Less of one item, and Love and Not for me of one song, replace each other.

The suggestions of later phases read ``hidden_now`` (a per-person set in memory, kept current
here) on an app's request, and ``hidden``, ``levels`` and the profile in the background.
"""

from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

import anyio

from shijhon.matching.normalize import fold
from shijhon.playlists.model import Track
from shijhon.store import Store
from shijhon.taste import changes as decisions
from shijhon.taste import library, temporary
from shijhon.taste.changes import MAX_ID
from shijhon.taste.changes import SteeringError as SteeringError
from shijhon.taste.tuning import BOOST, BOOST_FLOOR, DAY, TURN_OFF

SOURCES = ("app", "dashboard", "agent")
SNOOZE_DAYS = 30
ACTIONS: dict[str, tuple[str, ...]] = {
    "hide": ("song", "album", "artist"),
    "boost": ("artist", "genre"),
    "turn_off": ("artist", "genre"),
    "love": ("song",),
    "not_for_me": ("song",),
}
REPLACES = {"boost": "turn_off", "turn_off": "boost", "love": "not_for_me", "not_for_me": "love"}


@dataclass(frozen=True)
class Entry:
    id: int
    action: str
    kind: str
    item_id: str
    name: str
    artist_id: str
    source: str
    created_at: float
    undone_at: float | None = None
    undone_by: str | None = None
    agent_id: str = ""
    note: str = ""
    track: Track | None = None


@dataclass(frozen=True)
class Hidden:
    """What is never suggested to a person: hidden or one-star songs, albums and artists
    (one-star ones while rating steering is on), and songs marked Not for me."""

    songs: frozenset[str] = frozenset()
    albums: frozenset[str] = frozenset()
    artists: frozenset[str] = frozenset()
    artist_names: frozenset[str] = frozenset()

    def hides(self, song: str = "", album: str = "", artists: Iterable[str] = ()) -> bool:
        return song in self.songs or album in self.albums or any(a in self.artists for a in artists)

    def __bool__(self) -> bool:
        return bool(self.songs or self.albums or self.artists or self.artist_names)


@dataclass
class _Snoozes:
    permanent: Hidden
    deadlines: dict[str, float]
    next_expiry: float = 0.0


@dataclass(frozen=True)
class Levels:
    """Boost and Less, as factors on affinity: by artist ID, and by folded genre."""

    artists: dict[str, float] = field(default_factory=dict)
    genres: dict[str, float] = field(default_factory=dict)
    aliases: dict[str, str] = field(default_factory=dict)

    def affinity(self, artist_id: str, name: str, value: float) -> float:
        """A name-only choice continues to apply when the artist enters the library."""
        factor = self.artists.get(artist_id)
        if factor is None:
            factor = self.artists.get("name:" + fold(name), 1.0)
        if factor > 1:
            return max(value, BOOST_FLOOR) * factor
        return value * factor if value > 0 else value


@dataclass(frozen=True)
class Settings:
    rating_steering: bool = True
    earlier_ratings: bool = True
    source: str = ""
    changed_at: float | None = None
    stop_learning: bool = False
    new_music: str = "rolling"
    mix_percent: int = 80
    prompt_percent: int = 90
    agent_percent: int = 90


@dataclass(frozen=True)
class Ratings:
    """The person's ratings as Shijhon knows them: one-star items by kind, how many of them
    are earlier ones (given before Shijhon's first read), and four- and five-star items."""

    one_star: dict[str, int]
    earlier_one_star: int
    more: int
    read_at: float | None


def _entry(row: Any) -> Entry:
    return Entry(
        int(row["id"]),
        str(row["action"]),
        str(row["kind"]),
        str(row["item_id"]),
        str(row["name"]),
        str(row["artist_id"]),
        str(row["source"]),
        float(row["created_at"]),
        float(row["undone_at"]) if row["undone_at"] is not None else None,
        str(row["undone_by"]) if row["undone_by"] is not None else None,
        str(row["agent_id"]),
        str(row["note"]),
        Track.model_validate_json(row["track"]) if row["track"] else None,
    )


def _source(source: str) -> str:
    if source not in SOURCES:
        raise SteeringError(f"Unknown source {source!r}.")
    return source


class Steering:
    def __init__(
        self,
        store: Store,
        *,
        clock: Callable[[], float] = time.time,
        library_id: str = "",
    ) -> None:
        self.store = store
        self.clock = clock
        # Told of a person whose steering changed: their profile soon.
        self.changed: Callable[[str], None] | None = None
        self._hidden: dict[str, Hidden] = {}
        self._snoozes: dict[str, _Snoozes] = {}
        self._refreshing = anyio.Lock()
        self._refresh_owner: str | None = None
        self._stopped: set[str] = set()
        self.learning_changed: Callable[[str], None] | None = None
        self.follows_changed: Callable[[str], Awaitable[None]] | None = None
        self.library_id = library_id

    async def load(self) -> None:
        """Load the in-memory filters before accepting app requests."""
        self._stopped = {
            str(row[0])
            for row in await self.store.fetchall(
                "SELECT owner_id FROM taste_settings WHERE stop_learning=1"
            )
        }
        rows = await self.store.fetchall(
            "SELECT owner_id FROM taste_steering WHERE undone_at IS NULL"
            " UNION SELECT owner_id FROM taste_ratings WHERE rating = 1"
            " UNION SELECT owner_id FROM taste_snoozes WHERE expires_at>?",
            [self.clock()],
        )
        for row in rows:
            await self.refresh(str(row["owner_id"]))

    def _told(self, owner: str) -> None:
        if self.changed is not None:
            self.changed(owner)

    # --- entries ----------------------------------------------------------------------

    async def steer(
        self,
        owner: str,
        action: str,
        kind: str,
        item_id: str,
        *,
        source: str,
        name: str = "",
        artist_id: str = "",
        track: Track | None = None,
    ) -> Entry:
        """Record a steering choice (the one in effect when it is already)."""
        entry, _ = await self._steer(owner, action, kind, item_id, source, name, artist_id, track)
        return entry

    async def react(
        self,
        owner: str,
        action: str,
        kind: str,
        item_id: str,
        *,
        name: str,
        artist_id: str = "",
        track: Track | None = None,
    ) -> int | None:
        """A song menu or Tune choice. A repeat needs no Undo and keeps the original."""
        entry, changed = await self._steer(
            owner, action, kind, item_id, "dashboard", name, artist_id, track, reversible=True
        )
        return entry.id if changed else None

    async def _steer(
        self,
        owner: str,
        action: str,
        kind: str,
        item_id: str,
        source: str,
        name: str,
        artist_id: str,
        track: Track | None,
        *,
        reversible: bool = False,
    ) -> tuple[Entry, bool]:
        if kind not in ACTIONS.get(action, ()):
            raise SteeringError(f"{action!r} does not apply to a {kind!r}.")
        _source(source)
        item = fold(item_id) if kind == "genre" else item_id.strip()
        if not item or len(item) > MAX_ID or len(artist_id) > MAX_ID:
            raise SteeringError("Choose a valid item.")
        if track is not None and (track.id != item or kind != "song"):
            raise SteeringError("Choose the song you listened to.")
        snapshot = track.model_dump_json() if track and item.startswith("sh.tr.") else None
        now = self.clock()
        async with self.store.transaction() as db:
            if await db.execute_fetchall("SELECT 1 FROM taste_removed WHERE owner_id=?", [owner]):
                raise SteeringError("Sign in again before changing your taste.")
            items = {item}
            if action in ("love", "not_for_me"):
                await library.expand_songs(db.execute_fetchall, items)
            matches = list(
                await db.execute_fetchall(
                    "SELECT * FROM taste_steering WHERE owner_id=? AND kind=?"
                    " AND item_id IN (SELECT value FROM json_each(?))"
                    " AND action IN (?,?) AND undone_at IS NULL ORDER BY id DESC",
                    [owner, kind, json.dumps(sorted(items)), action, REPLACES.get(action, action)],
                )
            )
            # A link can appear after two independent reactions. Keep only the latest.
            if len(matches) > 1:
                await db.executemany(
                    "UPDATE taste_steering SET undone_at=?, undone_by=?, track=NULL, previous=NULL"
                    " WHERE id=?",
                    [(now, source, row["id"]) for row in matches[1:]],
                )
            existing = matches[0] if matches else None
            if (
                existing
                and existing["action"] == action
                and (reversible or not existing["agent_id"])
            ):
                if len(matches) == 1:
                    return _entry(existing), False
                entry, changed = _entry(existing), False
            else:
                target = None
                if action in ("hide", "boost", "turn_off"):
                    control = "hide" if action == "hide" else "level"
                    target = (control, kind, item)
                saved = (
                    await temporary.previous(db, owner, target, existing) if reversible else None
                )
                if target:
                    await decisions.personal(db, owner, target)
                if existing is not None:
                    await db.execute(
                        "UPDATE taste_steering SET undone_at=?, undone_by=?, track=NULL,"
                        " previous=CASE WHEN ? THEN previous END WHERE id=?",
                        [now, source, reversible, existing["id"]],
                    )
                cursor = await db.execute(
                    "INSERT INTO taste_steering"
                    " (owner_id,action,kind,item_id,name,artist_id,source,"
                    " created_at,track,previous)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING *",
                    [
                        owner,
                        action,
                        kind,
                        item,
                        name[:300],
                        artist_id,
                        source,
                        now,
                        snapshot,
                        saved,
                    ],
                )
                row = await cursor.fetchone()
                assert row is not None
                entry, changed = _entry(row), True
        await self._updated(owner, False)
        return entry, changed

    async def undo(
        self, owner: str, entry_id: int, *, source: str, reaction_only: bool = False
    ) -> Entry | None:
        """Take a steering entry back; None when the person has no such entry in effect."""
        _source(source)
        async with self.store.transaction() as db:
            cursor = await db.execute(
                "UPDATE taste_steering SET undone_at=?, undone_by=?, track=NULL"
                " WHERE owner_id=? AND id=? AND undone_at IS NULL"
                " AND (?=0 OR previous IS NOT NULL) RETURNING *",
                [self.clock(), source, owner, entry_id, reaction_only],
            )
            row = await cursor.fetchone()
            if row is not None and row["action"] in ("hide", "boost", "turn_off"):
                control = "hide" if row["action"] == "hide" else "level"
                await decisions.personal(db, owner, (control, row["kind"], row["item_id"]))
            if row is not None and row["previous"]:
                await temporary.restore(db, owner, row)
        if row is None:
            return None
        await self._updated(owner, False)
        return _entry(row)

    async def snooze(
        self, owner: str, song: str, name: str, *, track: Track | None = None
    ) -> int | None:
        """Hide this song for 30 days. A repeat never extends an existing hide."""
        if not song or len(song) > MAX_ID or (track and track.id != song):
            raise SteeringError("Choose a valid song.")
        snapshot = track.model_dump_json() if track and song.startswith("sh.tr.") else None
        now = self.clock()
        async with self.store.transaction() as db:
            if await db.execute_fetchall("SELECT 1 FROM taste_removed WHERE owner_id=?", [owner]):
                raise SteeringError("Sign in again before changing your taste.")
            if self.hidden_now(owner).hides(song):
                return None
            await db.execute(
                "DELETE FROM taste_snoozes WHERE owner_id=? AND item_id=? AND expires_at<=?",
                [owner, song, now],
            )
            cursor = await db.execute(
                "INSERT INTO taste_snoozes (owner_id,item_id,name,expires_at,track)"
                " VALUES (?,?,?,?,?)"
                " ON CONFLICT(owner_id,item_id) DO NOTHING RETURNING id",
                [owner, song, name[:MAX_ID], now + SNOOZE_DAYS * DAY, snapshot],
            )
            row = await cursor.fetchone()
        if not row:
            return None
        await self._updated(owner, False)
        return int(row[0])

    async def snoozes(self, owner: str) -> list[dict[str, Any]]:
        return [
            dict(r) | {"track": Track.model_validate_json(r["track"]) if r["track"] else None}
            for r in await self.store.fetchall(
                "SELECT id, item_id, name, expires_at, track FROM taste_snoozes"
                " WHERE owner_id=? AND expires_at>? ORDER BY expires_at",
                [owner, self.clock()],
            )
        ]

    async def unsnooze(self, owner: str, ident: int) -> bool:
        async with self.store.transaction() as db:
            cursor = await db.execute(
                "DELETE FROM taste_snoozes WHERE owner_id=? AND id=? AND expires_at>?",
                [owner, ident, self.clock()],
            )
            if not cursor.rowcount:
                return False
        await self._updated(owner, False)
        return True

    async def entries(self, owner: str, *, undone: bool = False, limit: int = 1000) -> list[Entry]:
        """The person's steering entries in effect, newest first (``undone``: also those
        taken back)."""
        rows = await self.store.fetchall(
            "SELECT * FROM taste_steering WHERE owner_id=?"
            + ("" if undone else " AND undone_at IS NULL")
            + " ORDER BY created_at DESC, id DESC LIMIT ?",
            [owner, limit],
        )
        return [_entry(r) for r in rows]

    async def agent_changes(
        self,
        owner: str,
        agent_id: str,
        changes: Sequence[dict[str, str]],
        *,
        rating_steering: bool | None = None,
        idempotency_key: str,
        dry_run: bool = False,
        input_hash: str = "",
    ) -> dict[str, Any]:
        async with self.store.transaction() as db:
            result, follows = await decisions.batch(
                db,
                owner,
                agent_id,
                self.library_id,
                changes,
                rating_steering,
                idempotency_key,
                dry_run,
                self.clock(),
                input_hash=input_hash,
            )
        if not dry_run:
            await self._updated(owner, follows)
        return result

    async def agent_history(self, owner: str) -> list[dict[str, Any]]:
        rows = await self.store.fetchall(
            "SELECT id, agent_id, agent_name, action, kind, item_id, name, note, created_at"
            " FROM taste_agent_changes WHERE owner_id=? ORDER BY id DESC",
            [owner],
        )
        return [dict(row) for row in rows]

    async def undo_agent(self, owner: str, agent_id: str, *, undo_id: int | None = None) -> int:
        async with self.store.transaction() as db:
            count, follows = await decisions.undo(db, owner, agent_id, undo_id, self.clock())
        if count:
            await self._updated(owner, follows)
        return count

    async def _updated(self, owner: str, follows: bool) -> None:
        with anyio.CancelScope(shield=True):
            self._told(owner)
            await self.refresh(owner)
            if follows and self.follows_changed is not None:
                await self.follows_changed(owner)

    # --- skips noticed ----------------------------------------------------------------

    async def skips(
        self, owner: str, *, since: float = 0.0, limit: int = 50
    ) -> list[dict[str, Any]]:
        """The skips Shijhon noticed lately, newest first, with whether each was undone."""
        if self.stopped(owner):
            return []
        rows = await self.store.fetchall(
            "SELECT app, started_at, song_id, kind, listened, undone FROM taste_skips"
            " WHERE owner_id=? AND started_at >= ? ORDER BY started_at DESC LIMIT ?",
            [owner, since, limit],
        )
        return [dict(r) for r in rows]

    async def undo_skip(self, owner: str, app: str, started_at: float) -> bool:
        """Take a noticed skip back: it no longer counts."""
        async with self.store.transaction() as db:
            cursor = await db.execute(
                "UPDATE taste_skips SET undone=1 WHERE owner_id=? AND app=? AND started_at=?"
                " AND undone=0",
                [owner, app, started_at],
            )
            changed = cursor.rowcount > 0
        if changed:
            self._told(owner)
        return changed

    # --- the switches -----------------------------------------------------------------

    async def settings(self, owner: str) -> Settings:
        row = await self.store.fetchone("SELECT * FROM taste_settings WHERE owner_id=?", [owner])
        if row is None:
            return Settings()
        return Settings(
            bool(row["rating_steering"]),
            bool(row["earlier_ratings"]),
            str(row["source"]),
            float(row["changed_at"]),
            bool(row["stop_learning"]),
            str(row["new_music"]),
            int(row["mix_percent"]),
            int(row["prompt_percent"]),
            int(row["agent_percent"]),
        )

    def stopped(self, owner: str) -> bool:
        return owner in self._stopped

    async def set_preferences(
        self,
        owner: str,
        *,
        stop_learning: bool,
        new_music: str,
        mix_percent: int,
        prompt_percent: int,
        agent_percent: int,
    ) -> None:
        shares = (mix_percent, prompt_percent, agent_percent)
        if not isinstance(stop_learning, bool) or new_music not in ("rolling", "weekly"):
            raise SteeringError("Choose a listening setting and a release playlist.")
        if any(type(s) is not int or not 1 <= s <= 100 for s in shares):
            raise SteeringError("Enter a whole percentage from 1 to 100.")
        async with self.store.transaction() as db:
            await db.execute(
                "INSERT INTO taste_settings (owner_id, source, changed_at, stop_learning,"
                " new_music, mix_percent, prompt_percent, agent_percent)"
                " VALUES (?, 'dashboard', ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (owner_id) DO UPDATE SET stop_learning=excluded.stop_learning,"
                " new_music=excluded.new_music, mix_percent=excluded.mix_percent,"
                " prompt_percent=excluded.prompt_percent, agent_percent=excluded.agent_percent",
                [owner, self.clock(), int(stop_learning), new_music, *shares],
            )
            # Commit the schedule with the setting. Otherwise a restart between
            # the writes could leave a weekly list refreshing every day.
            cadence = "daily" if new_music == "rolling" else "weekly"
            await db.execute(
                "UPDATE playlist_mixes SET definition=json_set(definition,'$.cadence',?),due=?"
                " WHERE owner=? AND json_extract(definition,'$.new_from_artists')=1"
                " AND json_extract(definition,'$.cadence') NOT IN ('manual',?)",
                [cadence, self.clock() + (DAY if cadence == "daily" else 7 * DAY), owner, cadence],
            )
            changed = stop_learning != self.stopped(owner)
            if changed:
                # A profile with the old inputs cannot be used for new suggestions. Its
                # underlying logs and the person's explicit preferences stay untouched.
                await db.execute("DELETE FROM taste_artists WHERE owner_id=?", [owner])
                await db.execute(
                    "UPDATE taste_profiles SET due_at=0, computed_at=NULL WHERE owner_id=?", [owner]
                )
                await db.execute("DELETE FROM new_release_scores WHERE owner_id=?", [owner])
                await db.execute(
                    "UPDATE new_release_accounts SET next_at=0 WHERE owner_id=?", [owner]
                )
                await db.execute(
                    "UPDATE new_release_artists SET played=0 WHERE owner_id=?", [owner]
                )
        if changed:
            if stop_learning:
                self._stopped.add(owner)
            else:
                self._stopped.discard(owner)
            if self.learning_changed is not None:
                self.learning_changed(owner)
            self._told(owner)
            if self.follows_changed is not None:
                await self.follows_changed(owner)

    async def set_rating_steering(self, owner: str, on: bool, *, source: str) -> None:
        await self._switch(owner, "rating_steering", on, source)

    async def set_earlier_ratings(self, owner: str, on: bool, *, source: str) -> None:
        """Whether ratings given before Shijhon first read them count (their Undo)."""
        await self._switch(owner, "earlier_ratings", on, source)

    async def _switch(self, owner: str, column: str, on: bool, source: str) -> None:
        _source(source)
        assert column in ("rating_steering", "earlier_ratings")
        async with self.store.transaction() as db:
            if column == "rating_steering":
                await decisions.personal(db, owner, ("ratings", "settings", ""))
            await db.execute(
                f"INSERT INTO taste_settings (owner_id, {column}, source, changed_at)"
                " VALUES (?, ?, ?, ?) ON CONFLICT (owner_id) DO UPDATE SET"
                f" {column}=excluded.{column},"
                " source=excluded.source, changed_at=excluded.changed_at",
                [owner, int(on), source, self.clock()],
            )
        await self.refresh(owner)
        self._told(owner)

    async def ratings(self, owner: str) -> Ratings:
        rows = await self.store.fetchall(
            "SELECT r.kind, r.rating, r.first_seen <= COALESCE(p.ratings_first, -1) AS earlier"
            " FROM taste_ratings r LEFT JOIN taste_profiles p ON p.owner_id = r.owner_id"
            " WHERE r.owner_id=?",
            [owner],
        )
        one: dict[str, int] = {"song": 0, "album": 0, "artist": 0}
        earlier = more = 0
        for row in rows:
            if int(row["rating"]) == 1:
                one[str(row["kind"])] += 1
                earlier += int(bool(row["earlier"]))
            elif int(row["rating"]) >= 4:
                more += 1
        read = await self.store.fetchone(
            "SELECT ratings_at FROM taste_profiles WHERE owner_id=?", [owner]
        )
        read_at = read["ratings_at"] if read is not None else None
        return Ratings(one, earlier, more, float(read_at) if read_at is not None else None)

    # --- what suggestions read --------------------------------------------------------

    def hidden_now(self, owner: str) -> Hidden:
        """What is never suggested to the person, from memory: for an app's request."""
        timed = self._snoozes.get(owner)
        if timed and (now := self.clock()) >= timed.next_expiry:
            active = {song: end for song, end in timed.deadlines.items() if end > now}
            if active:
                timed.deadlines = active
                timed.next_expiry = min(active.values())
            else:
                del self._snoozes[owner]
            self._hidden[owner] = replace(
                timed.permanent, songs=timed.permanent.songs.union(active)
            )
        return self._hidden.get(owner, Hidden())

    async def hidden(self, owner: str) -> Hidden:
        """``hidden_now``, read again from the database."""
        return await self.refresh(owner)

    async def refresh(self, owner: str) -> Hidden:
        """Do not let an older read overwrite a newer choice after a slow alias lookup."""
        async with self._refreshing:
            self._refresh_owner = owner
            try:
                return await self._refresh(owner)
            finally:
                self._refresh_owner = None

    async def _refresh(self, owner: str) -> Hidden:
        settings = await self.settings(owner)
        rows = await self.store.fetchall(
            "SELECT kind, item_id FROM taste_steering WHERE owner_id=? AND undone_at IS NULL"
            " AND action IN ('hide', 'not_for_me')",
            [owner],
        )
        found: dict[str, set[str]] = {"song": set(), "album": set(), "artist": set()}
        for row in rows:
            found[str(row["kind"])].add(str(row["item_id"]))
        if settings.rating_steering:
            rated = await self.store.fetchall(
                "SELECT r.kind, r.item_id FROM taste_ratings r LEFT JOIN taste_profiles p"
                " ON p.owner_id = r.owner_id WHERE r.owner_id=? AND r.rating = 1"
                " AND (? OR r.first_seen > COALESCE(p.ratings_first, -1))",
                [owner, int(settings.earlier_ratings)],
            )
            for row in rated:
                found[str(row["kind"])].add(str(row["item_id"]))
        await library.add_aliases(self.store, found["song"], found["album"])
        artists = frozenset(found["artist"])
        hidden = Hidden(
            frozenset(found["song"]),
            frozenset(found["album"]),
            artists,
            frozenset(await library.hidden_names(self.store, self.library_id, owner, artists)),
        )
        deadlines = await temporary.deadlines(self.store, owner, self.clock())
        if self._refresh_owner is None:
            return Hidden()  # removed while resolving aliases
        if deadlines:
            self._snoozes[owner] = _Snoozes(hidden, deadlines)
            return self.hidden_now(owner)
        self._snoozes.pop(owner, None)
        if hidden:
            self._hidden[owner] = hidden
        else:
            self._hidden.pop(owner, None)
        return hidden

    async def levels(self, owner: str) -> Levels:
        rows = await self.store.fetchall(
            "SELECT action, kind, item_id, name FROM taste_steering WHERE owner_id=?"
            " AND undone_at IS NULL AND action IN ('boost', 'turn_off')",
            [owner],
        )
        artists: dict[str, float] = {}
        genres: dict[str, float] = {}
        for row in rows:
            factor = BOOST if row["action"] == "boost" else TURN_OFF
            (artists if row["kind"] == "artist" else genres)[str(row["item_id"])] = factor
        named = {ident for ident in artists if ident.startswith("name:")}
        aliases: dict[str, str] = {}
        if named:
            known = await self.store.fetchall(
                "SELECT artist_id, name FROM taste_artists WHERE owner_id=?", [owner]
            )
            people = [(r["artist_id"], r["name"]) for r in known]
            people.extend((r["item_id"], r["name"]) for r in rows if r["kind"] == "artist")
            for key, native in library.artist_aliases(people).items():
                if key in named:
                    aliases[key] = native
                    # Preserve the name-only entry for Undo, but never let it override
                    # an exact choice or apply it to multiple artists who share a name.
                    factor = artists.pop(key)
                    if native:
                        artists.setdefault(native, factor)
        return Levels(artists, genres, aliases)

    async def hidden_tracks(self, owner: str, tracks: Sequence[Track]) -> set[str]:
        """IDs of resolved songs hidden by song, album or artist, including aliases."""
        hidden = self.hidden_now(owner)
        if not hidden or not tracks:
            return set()
        return await library.hidden_tracks(self.store, self.library_id, hidden, tracks)

    def forget(self, owner: str) -> None:
        if self._refresh_owner == owner:
            self._refresh_owner = None
        self._hidden.pop(owner, None)
        self._snoozes.pop(owner, None)
        self._stopped.discard(owner)

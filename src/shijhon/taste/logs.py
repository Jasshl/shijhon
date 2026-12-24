# ruff: noqa: S608 -- SQL identifiers and placeholders are constants; values are bound.
"""Each person's listening logs, kept locally (DESIGN section 9):

- **plays**: each play an app submitted and Navidrome acknowledged (each ``scrobble``
  submission, at the time it gives, the same song at two times twice) and each
  ``reportPlayback`` stop Navidrome counted (``views/collection_requests.py``
  confirms both): the time, the song and the app. Kept a year.
- **now playing**: each report that a song plays, owned songs too, with the position when
  the app gives one. Kept 90 days.
- **exposures**: each song Shijhon published to the person in a mix, a described or an
  agent's playlist (``playlists/service.py``, in the publication's own transaction) or a
  radio (``views/radio.py``), with its source, run, place and numbers. Kept a year. Apps
  ask for radios often and show a part of them: a radio's song is kept once per seed and
  day, and counts as exposed only once a now-playing report for it follows
  (``started_at``, within ``RADIO_STARTED_SECONDS``). A radio song is never ignored.
- **skips**, derived from the first two every hour: a song reported as playing and
  followed on the same app by another song, never played: within ``min(30 s, half the
  song)`` a definite skip, before half the song a probable one.

An app's request only puts a record in memory (``played``, ``now_playing``, ``exposed``,
``rated``): the background writes what waits every few seconds, in one transaction, so
recording never slows a scrobble. At most ``QUEUE_LIMIT`` records wait; more are dropped
(and counted in the log). A batch that could not be written waits again, and a stop writes
what waits once more, for at most ``DRAIN_SECONDS``.
"""

from __future__ import annotations

import itertools
import json
import logging
import math
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import aiosqlite
import anyio

from shijhon.store import Store
from shijhon.taste import library
from shijhon.taste.tuning import (
    AGENT_RECEIPT_DAYS,
    DAY,
    DEFINITE_SKIP_SECONDS,
    DRAIN_SECONDS,
    EXPOSURES_KEEP_DAYS,
    FLUSH_ITEMS,
    FLUSH_SECONDS,
    MAINTAIN_SECONDS,
    NOW_PLAYING_KEEP_DAYS,
    PLAY_SLACK_SECONDS,
    PLAYS_KEEP_DAYS,
    QUEUE_LIMIT,
    RADIO_STARTED_SECONDS,
    SKIP_SETTLE_SECONDS,
    SKIP_WINDOW_SECONDS,
    SKIPS_KEEP_DAYS,
    UNKNOWN_LENGTH_SECONDS,
)

log = logging.getLogger(__name__)

SOURCES = ("mix", "described", "agent", "radio")
APP_LENGTH = 200  # an app's name as kept
ID_LENGTH = 300


@dataclass(frozen=True)
class Exposure:
    song_id: str
    numbers: Mapping[str, Any]
    reason: str = ""
    catalog_id: str = ""


@dataclass(frozen=True)
class Skip:
    owner_id: str
    app: str
    started_at: float
    song_id: str
    kind: str  # "definite", "probable"
    listened: float


def _clean(text: str, length: int) -> str:
    return text[:length]


class TasteLogs:
    def __init__(
        self,
        store: Store,
        library_id: str,
        *,
        clock: Callable[[], float] = time.time,
        stopping: Callable[[], bool] = lambda: False,
    ) -> None:
        self.store = store
        self.library_id = library_id
        self.clock = clock
        self.stopping = stopping
        self._waiting: deque[tuple[str, tuple[Any, ...]]] = deque()
        self._wake = anyio.Event()
        self.dropped = 0  # observable: records dropped because too much waited
        # The radio songs recorded today (owner, seed, song), so a radio asked for again
        # puts nothing in memory; emptied when the day changes.
        self._radio_day = ""
        self._radio_seen: set[tuple[str, str, str]] = set()
        # Accounts the hourly sweep removed: what they still had waiting is not written.
        self.removed: set[str] = set()
        self.stopped: Callable[[str], bool] = lambda owner: False
        # A pause can arrive between resolving a catalog ID and taking the write lock.
        self._epochs: dict[str, int] = {}
        # Told of an account whose ratings an app changed: its profile soon.
        self.rating_changed: Callable[[str], None] | None = None
        self.refresh_hidden: Callable[[str], Awaitable[object]] | None = None
        # A catalog song's native ID when the library has it (``sh.tr.`` IDs a radio
        # showed), looked up when writing: a played radio song is matched by either.
        self.native: Callable[[str], Awaitable[str | None]] | None = None

    # --- what requests tell (in memory, never waiting) --------------------------------

    def _put(self, kind: str, row: tuple[Any, ...]) -> None:
        if row[0] in self.removed or (kind != "rating" and self.stopped(row[0])):
            return
        if len(self._waiting) >= QUEUE_LIMIT:
            self._lost(1)
            return
        self._waiting.append((kind, row))
        if len(self._waiting) >= FLUSH_ITEMS:
            self._wake.set()

    def _lost(self, count: int) -> None:
        before = self.dropped
        self.dropped += count
        if before == 0 or before // 1000 != self.dropped // 1000:
            log.warning("taste logs: %d records dropped (too many waiting)", self.dropped)

    def played(self, owner: str, app: str, plays: Iterable[tuple[str, float]], via: str) -> None:
        """Plays Navidrome acknowledged: each submission (song ID, when it was played), in
        order; the same song at two times is two plays."""
        assert via in ("scrobble", "report")
        for song, at in plays:
            if song and len(song) <= ID_LENGTH:
                self._put("play", (owner, float(at), song, _clean(app, APP_LENGTH), via))

    def now_playing(
        self,
        owner: str,
        app: str,
        song: str,
        position: float | None,
        *,
        device: str = "",
        shown: str = "",
    ) -> None:
        """A report that a song plays (``position``: seconds into it, when given;
        ``device``: the app's instance ID; ``shown``: the ID the app sent, when Shijhon
        forwarded another - a catalog song's native one)."""
        if song and len(song) <= ID_LENGTH:
            given = position if position is not None and 0 <= position < 10 * DAY else None
            row = (owner, self.clock(), song, _clean(app, APP_LENGTH), given, device[:200])
            self._put("now", (*row, shown[:ID_LENGTH] if shown != song else ""))

    def exposed(self, owner: str, source: str, run: str, songs: Sequence[Exposure]) -> None:
        """Songs Shijhon just showed the person (a radio), in their order: each once per
        seed and day."""
        assert source in SOURCES
        if self.stopped(owner) or owner in self.removed:
            return
        now = self.clock()
        day = _day(now) if source == "radio" else ""
        if day and day != self._radio_day:
            self._radio_day, self._radio_seen = day, set()
        for position, item in enumerate(songs):
            if day:
                key = (owner, run, item.song_id)
                if key in self._radio_seen:
                    continue
                self._radio_seen.add(key)
            self._put("exposure", _exposure_row(owner, now, source, run, position, item, day))

    def rated(self, owner: str, item: str, rating: int) -> None:
        """A rating an app set through Shijhon and Navidrome accepted (0: cleared)."""
        if item and len(item) <= ID_LENGTH and 0 <= rating <= 5:
            self._put("rating", (owner, item, rating, self.clock()))

    def learning_changed(self, owner: str) -> None:
        self._epochs[owner] = self._epochs.get(owner, 0) + 1
        self._waiting = deque(
            (kind, row) for kind, row in self._waiting if row[0] != owner or kind == "rating"
        )
        self._radio_seen = {key for key in self._radio_seen if key[0] != owner}

    def forget(self, owner: str) -> None:
        """An account the sweep removed: what it has waiting goes, and nothing more of it
        is written."""
        self.removed.add(owner)
        self._epochs.pop(owner, None)
        kept = [item for item in self._waiting if item[1][0] != owner]
        self._waiting.clear()
        self._waiting.extend(kept)

    # --- in a caller's transaction --------------------------------------------------------

    async def expose(
        self,
        db: aiosqlite.Connection,
        owner: str,
        source: str,
        run: str,
        songs: Sequence[Exposure],
    ) -> None:
        """Songs published to the person, written in the publication's transaction."""
        assert source in SOURCES
        if self.stopped(owner) or owner in self.removed:
            return
        now = self.clock()
        await db.executemany(
            "INSERT INTO taste_exposures"
            " (owner_id, exposed_at, song_id, source, run, position, numbers, reason,"
            " day, catalog_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    *_exposure_row(owner, now, source, run, position, item),
                    item.catalog_id[:ID_LENGTH],
                )
                for position, item in enumerate(songs)
            ],
        )

    # --- the background ---------------------------------------------------------------

    async def run(self) -> None:
        """Write what waits every few seconds; once an hour, retention and skips. Stopped,
        it writes what waits once more, for at most ``DRAIN_SECONDS``."""
        maintained = 0.0
        try:
            while not self.stopping():
                with anyio.move_on_after(FLUSH_SECONDS):
                    await self._wake.wait()
                self._wake = anyio.Event()
                try:
                    await self.flush()
                except Exception as exc:
                    log.warning("taste logs: not written: %s", type(exc).__name__)
                if self.clock() - maintained >= MAINTAIN_SECONDS:
                    maintained = self.clock()
                    try:
                        await self.maintain()
                    except Exception as exc:
                        log.warning("taste logs: upkeep failed: %s", type(exc).__name__)
        finally:
            with anyio.CancelScope(shield=True), anyio.move_on_after(DRAIN_SECONDS):
                try:
                    await self.flush()
                except Exception as exc:
                    log.warning("taste logs: not written at the stop: %s", type(exc).__name__)

    async def flush(self) -> int:
        """Write everything that waits, in one transaction; how many records. A batch that
        could not be written waits again (ahead of what came meanwhile, within the
        limit)."""
        if not self._waiting:
            return 0
        taken = [item for item in self._waiting if item[1][0] not in self.removed]
        self._waiting.clear()
        epochs = self._epochs.copy()
        try:
            written = await self._write(taken)
        except BaseException:
            taken = [
                (kind, row)
                for kind, row in taken
                if row[0] not in self.removed
                and (kind == "rating" or epochs.get(row[0]) == self._epochs.get(row[0]))
            ]
            room = max(0, QUEUE_LIMIT - len(self._waiting))
            self._waiting.extendleft(reversed(taken[:room]))
            if len(taken) > room:
                self._lost(len(taken) - room)
            raise
        # The batch has committed. A failed refresh must never requeue its plays.
        if self.refresh_hidden is not None:
            for owner in {row[0] for kind, row in taken if kind == "rating"} - self.removed:
                await self.refresh_hidden(owner)
        return written

    async def _write(self, taken: list[tuple[str, tuple[Any, ...]]]) -> int:
        epochs = self._epochs.copy()
        plays = [row for kind, row in taken if kind == "play"]
        now = [row for kind, row in taken if kind == "now"]
        exposures = [row for kind, row in taken if kind == "exposure"]
        ratings = [row for kind, row in taken if kind == "rating"]
        kinds = await self._rating_kinds({row[1] for row in ratings}) if ratings else {}
        exposures = [await self._identified(row) for row in exposures]
        now = [await self._playing(row) for row in now]

        def keep(row: tuple[Any, ...]) -> bool:
            owner = row[0]
            return (
                owner not in self.removed
                and not self.stopped(owner)
                and epochs.get(owner) == self._epochs.get(owner)
            )

        async with self.store.transaction() as db:
            plays = list(filter(keep, plays))
            now = list(filter(keep, now))
            exposures = list(filter(keep, exposures))
            ratings = [row for row in ratings if row[0] not in self.removed]
            await db.executemany(
                "INSERT INTO taste_plays (owner_id, played_at, song_id, app, via)"
                " VALUES (?, ?, ?, ?, ?)",
                plays,
            )
            await db.executemany(
                "INSERT INTO taste_now_playing"
                " (owner_id, reported_at, song_id, app, position, device)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                [row[:6] for row in now],
            )
            # A radio's song once per seed and day, whether known by its native or its
            # catalog ID.
            await db.executemany(
                "INSERT OR IGNORE INTO taste_exposures (owner_id, exposed_at, song_id,"
                " source, run, position, numbers, reason, day, catalog_id)"
                " SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ? WHERE NOT EXISTS (SELECT 1"
                " FROM taste_exposures WHERE source = 'radio' AND owner_id = ? AND run = ?"
                " AND day = ? AND (song_id = ? OR (catalog_id <> '' AND catalog_id = ?)))",
                [(*row, row[0], row[4], row[8], row[2], row[9]) for row in exposures],
            )
            # A radio's song the person then started counts as exposed: by the ID played
            # or the one the app sent (a catalog song's), which becomes the native one.
            for owner, at, song, _, _, _, shown in now:
                await db.execute(
                    "UPDATE OR IGNORE taste_exposures SET started_at=?, song_id=?"
                    " WHERE source='radio' AND owner_id=? AND started_at IS NULL"
                    " AND (song_id IN (?, ?) OR catalog_id IN (?, ?))"
                    " AND exposed_at <= ? AND exposed_at >= ?",
                    [at, song, owner, song, shown or song, song, shown or song, at,
                     at - RADIO_STARTED_SECONDS],
                )  # fmt: skip
            for owner, item, rating, at in ratings:
                # An app's rating, or its clear (0), wins over a read that began before it;
                # given again, it is a new rating from now (not one from before Shijhon).
                await db.execute(
                    "INSERT INTO taste_ratings"
                    " (owner_id, kind, item_id, rating, first_seen, changed_at)"
                    " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (owner_id, kind, item_id)"
                    " DO UPDATE SET rating = excluded.rating, changed_at = excluded.changed_at,"
                    " first_seen = excluded.first_seen",
                    [owner, kinds.get(item, "artist"), item, rating, at, at],
                )
        if self.rating_changed is not None:
            for owner in {row[0] for row in ratings}:
                self.rating_changed(owner)
        return len(plays) + len(now) + len(exposures) + len(ratings)

    async def _identified(self, row: tuple[Any, ...]) -> tuple[Any, ...]:
        """A radio exposure by its native ID when the library has the catalog song it
        showed, the catalog ID kept beside it (``catalog_id``)."""
        song, source = str(row[2]), str(row[3])
        native = None
        if source == "radio" and song.startswith("sh."):
            native = await self._native(song)
        if native:
            return (*row[:2], native, *row[3:], song)
        return (*row, song if song.startswith("sh.") else "")

    async def _playing(self, row: tuple[Any, ...]) -> tuple[Any, ...]:
        """A report that a catalog song plays, by the library's song for it when there is
        one (the catalog ID kept as the one the app sent)."""
        song = str(row[2])
        if song.startswith("sh.") and (native := await self._native(song)):
            return (*row[:2], native, *row[3:6], row[6] or song)
        return row

    async def _native(self, song: str) -> str | None:
        if self.native is None:
            return None
        try:
            return await self.native(song)
        except Exception as exc:
            log.info("taste logs: a catalog song not looked up: %s", type(exc).__name__)
            return None

    async def _rating_kinds(self, items: set[str]) -> dict[str, str]:
        """What each rated ID is: a song or an album of the library, else an artist (the
        three share one ``setRating``)."""
        found: dict[str, str] = {}
        for song in await library.songs(self.store, self.library_id, items):
            found[song] = "song"
        rest = sorted(items - set(found))
        for start in range(0, len(rest), library.CHUNK):
            chunk = rest[start : start + library.CHUNK]
            marks = ",".join("?" * len(chunk))
            # A just-added release already has verified native IDs in the ledger,
            # even before the next collection scan can see it.
            rows = await self.store.fetchall(
                "SELECT DISTINCT album_id, 'album' FROM collection_tracks WHERE library_id=?"
                f" AND album_id IN ({marks})"
                f" UNION SELECT album_id, 'album' FROM releases WHERE album_id IN ({marks})"
                f" UNION SELECT song_id, 'song' FROM track_links WHERE song_id IN ({marks})",
                [self.library_id, *chunk, *chunk, *chunk],
            )
            found.update({str(r[0]): str(r[1]) for r in rows})
        return found

    async def maintain(self) -> None:
        """Retention, then the skips of the last days."""
        now = self.clock()
        async with self.store.transaction() as db:
            await db.execute("DELETE FROM taste_snoozes WHERE expires_at < ?", [now])
            for sql, days in (
                ("DELETE FROM taste_agent_requests WHERE created_at < ?", AGENT_RECEIPT_DAYS),
                ("DELETE FROM taste_plays WHERE played_at < ?", PLAYS_KEEP_DAYS),
                ("DELETE FROM taste_now_playing WHERE reported_at < ?", NOW_PLAYING_KEEP_DAYS),
                ("DELETE FROM taste_skips WHERE started_at < ?", SKIPS_KEEP_DAYS),
                ("DELETE FROM taste_exposures WHERE exposed_at < ?", EXPOSURES_KEEP_DAYS),
            ):
                await db.execute(sql, [now - days * DAY])
        found = await self.derive_skips()
        if found:
            log.info("taste logs: %d skips noticed", found)

    async def derive_skips(self) -> int:
        """The skips among the reports of the last ``SKIP_WINDOW_SECONDS`` that had time
        to be played (``SKIP_SETTLE_SECONDS``); each is kept once (and an undone one stays
        undone). How many new ones."""
        now = self.clock()
        start, end = now - SKIP_WINDOW_SECONDS, now - SKIP_SETTLE_SECONDS
        # An app's instance ID, when it sent one, tells its devices apart.
        reports = await self.store.fetchall(
            "SELECT owner_id, app || CASE WHEN device = '' THEN '' ELSE char(31) || device END"
            " AS app, reported_at, song_id, position FROM taste_now_playing"
            " WHERE reported_at >= ? AND reported_at <= ? ORDER BY owner_id, 2, reported_at",
            [start, now],
        )
        reports = [r for r in reports if not self.stopped(str(r[0]))]
        if not reports:
            return 0
        plays = await self.store.fetchall(
            "SELECT owner_id, song_id, played_at FROM taste_plays WHERE played_at >= ?",
            [start - PLAY_SLACK_SECONDS],
        )
        played: dict[tuple[str, str], list[float]] = {}
        for row in plays:
            played.setdefault((str(row[0]), str(row[1])), []).append(float(row[2]))
        lengths = {
            s.song_id: s.duration
            for s in (
                await library.songs(self.store, self.library_id, {str(r[3]) for r in reports})
            ).values()
        }
        skips = find_skips(
            [(str(r[0]), str(r[1]), float(r[2]), str(r[3]), r[4]) for r in reports],
            played,
            lengths,
            until=end,
        )
        if not skips:
            return 0
        # A song the log has a play of from before is known to have been played; the
        # others wait for the profile to ask Navidrome (``history``).
        earlier = {
            (str(r[0]), str(r[1])): float(r[2])
            for r in await self.store.fetchall(
                "SELECT owner_id, song_id, MIN(played_at) FROM taste_plays"
                " WHERE song_id IN (SELECT value FROM json_each(?)) GROUP BY owner_id, song_id",
                [json.dumps(sorted({s.song_id for s in skips}))],
            )
        }

        def history(skip: Skip) -> str:
            first = earlier.get((skip.owner_id, skip.song_id))
            return "played" if first is not None and first < skip.started_at else "unknown"

        before = await self.store.fetchone("SELECT COUNT(*) AS n FROM taste_skips")
        async with self.store.transaction() as db:
            await db.executemany(
                "INSERT OR IGNORE INTO taste_skips (owner_id, app, started_at, song_id, kind,"
                " listened, history) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (s.owner_id, s.app, s.started_at, s.song_id, s.kind, s.listened, history(s))
                    for s in skips
                    if not self.stopped(s.owner_id) and s.owner_id not in self.removed
                ],
            )
        after = await self.store.fetchone("SELECT COUNT(*) AS n FROM taste_skips")
        return int(after["n"] if after else 0) - int(before["n"] if before else 0)


def _day(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).date().isoformat()


def _exposure_row(
    owner: str, at: float, source: str, run: str, position: int, item: Exposure, day: str = ""
) -> tuple[Any, ...]:
    numbers = {
        str(k): v
        for k, v in item.numbers.items()
        if (isinstance(v, (int, float)) and math.isfinite(v))
        or (isinstance(v, str) and len(v) < 200)
    }
    return (
        owner,
        at,
        item.song_id[:ID_LENGTH],
        source,
        run[:ID_LENGTH],
        position,
        json.dumps(numbers, allow_nan=False, default=str),
        item.reason[:500],
        day,
    )


def _interleaved(
    listening: Sequence[tuple[str, str, float, str, float, float | None]],
    n: int,
    lengths: Mapping[str, float],
) -> bool:
    """Whether the change from listening ``n`` to the next may be two devices of one app
    taking turns: a song comes back while it could still be playing (within its length)
    right after the other one - this one after the next, or the next after the one
    before."""

    def back(earlier: int, later: int) -> bool:
        if earlier < 0 or later >= len(listening):
            return False
        first, second = listening[earlier], listening[later]
        length = lengths.get(first[3], 0.0)
        return (
            first[:2] == second[:2]
            and first[3] == second[3]
            and second[2] < first[2] + (length if length > 0 else UNKNOWN_LENGTH_SECONDS)
        )

    return back(n, n + 2) or back(n - 1, n + 1)


def find_skips(
    reports: Sequence[tuple[str, str, float, str, float | None]],
    played: Mapping[tuple[str, str], Sequence[float]],
    lengths: Mapping[str, float],
    *,
    until: float,
) -> list[Skip]:
    """The skips in now-playing reports (owner, app, time, song, position), ordered by
    owner, app and time; ``app`` may carry the app's instance after a ``\x1f``. Repeated
    reports of one song are one listening; a listening is judged when another song followed
    it on the same app, started by ``until``. How long it was listened to: up to the next
    song's report, or - when the app gave positions - its last position plus the time from
    that report to the next song. A play of the song from shortly before the listening to
    shortly after the next song began means it was not skipped. Without an instance ID, a
    song reported again within its length after another one began may be a second device
    of the same app: no skip."""
    found: list[Skip] = []
    listening: list[tuple[str, str, float, str, float, float | None]] = []
    # Listenings: (owner, app, start, song, last report, position at it)
    for owner, app, at, song, position in reports:
        last = listening[-1] if listening else None
        if last is not None and last[:2] == (owner, app) and last[3] == song:
            listening[-1] = (owner, app, last[2], song, at, position)
        else:
            listening.append((owner, app, at, song, at, position))
    for n, (here, after) in enumerate(itertools.pairwise(listening)):
        owner, app, start, song, last_at, position = here
        if after[:2] != (owner, app) or start > until:
            continue
        length = lengths.get(song, 0.0)
        if "\x1f" not in app and _interleaved(listening, n, lengths):
            continue  # two devices of one app, perhaps: ambiguous
        following = after[2]
        heard = following - start
        if position is not None:
            heard = min(heard, position + (following - last_at))
        heard = max(0.0, heard)
        times = played.get((owner, song), ())
        if any(start - PLAY_SLACK_SECONDS <= t <= following + PLAY_SLACK_SECONDS for t in times):
            continue
        half = length / 2 if length > 0 else float("inf")
        if heard < min(DEFINITE_SKIP_SECONDS, half):
            kind = "definite"
        elif heard < half:
            kind = "probable"
        else:
            continue
        found.append(Skip(owner, app.split("\x1f", 1)[0], start, song, kind, round(heard, 1)))
    return found

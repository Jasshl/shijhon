"""Public music facts used by a mix. The keys do not identify a listener.

Cache hits are read in batches. A cold generation keeps partial results for the
next run even when a time budget interrupts the rest of the lookups.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections import OrderedDict
from collections.abc import Sequence
from typing import Any

from shijhon.playlists.listenbrainz import LOOKUP_ROWS, ListenBrainz, Similar
from shijhon.playlists.sound import Sound
from shijhon.store import Store
from shijhon.taste.tuning import DAY, POPULAR_DAYS, SIMILAR_DAYS

MAX_RECORDS = 100_000


def key(kind: str, *parts: object) -> str:
    fields = json.dumps(parts, ensure_ascii=False).encode()
    return kind + ":" + hashlib.sha256(fields).hexdigest()


class SoundCache:
    """Keep the analyzer's last recommendations per account in memory for previews.

    Unlike public music facts these IDs belong to one person's library. Only an
    identical set of seeds on the same analyzer can reuse them.
    """

    def __init__(self) -> None:
        self.saved: OrderedDict[str, tuple[Sound, frozenset[str], float, list[str]]] = OrderedDict()

    def remember(self, owner: str, sound: Sound, seeds: list[str], songs: list[str]) -> None:
        self.saved[owner] = sound, frozenset(seeds), time.monotonic() + DAY, songs
        self.saved.move_to_end(owner)
        if len(self.saved) > 256:
            self.saved.popitem(last=False)

    def read(self, owner: str, sound: Sound, seeds: list[str]) -> list[str]:
        if previous := self.saved.get(owner):
            analyzer, used, until, found = previous
            if analyzer is sound and time.monotonic() < until and used == frozenset(seeds):
                return found
        return []


class DiscoveryCache:
    def __init__(self, store: Store, *, local: bool = False) -> None:
        self.store = store
        self.local = local
        self.saved: dict[str, Any] = {}
        self.loaded: set[str] = set()
        self.pending: dict[str, tuple[float, str]] = {}

    async def load(self, keys: Sequence[str]) -> None:
        missing = sorted(set(keys) - self.loaded)
        for start in range(0, len(missing), 500):
            part = missing[start : start + 500]
            marks = ",".join("?" * len(part))
            rows = await self.store.fetchall(
                f"SELECT key,data FROM discovery_cache WHERE key IN ({marks}) AND expires>?",  # noqa: S608
                [*part, time.time()],
            )
            self.loaded.update(part)
            for row in rows:
                self.saved[row["key"]] = json.loads(row["data"])

    def keep(self, name: str, answer: Any, days: int) -> None:
        self.loaded.add(name)
        self.saved[name] = answer
        self.pending[name] = (time.time() + days * DAY, json.dumps(answer, allow_nan=False))

    async def flush(self) -> None:
        if not self.pending:
            return
        async with self.store.transaction() as db:
            await db.executemany(
                "INSERT OR REPLACE INTO discovery_cache(key,expires,data) VALUES(?,?,?)",
                [(name, *value) for name, value in self.pending.items()],
            )
            await db.execute("DELETE FROM discovery_cache WHERE expires<=?", [time.time()])
            await db.execute(
                "DELETE FROM discovery_cache WHERE key IN"
                " (SELECT key FROM discovery_cache ORDER BY expires DESC LIMIT -1 OFFSET ?)",
                [MAX_RECORDS],
            )
        self.pending.clear()

    async def together(
        self, listening: ListenBrainz, songs: list[tuple[str, str]], found: dict[int, Similar]
    ) -> None:
        """Seed lists by position. Keep a negative lookup only for a complete answer."""
        fingerprint = listening.token_fingerprint()
        keys = [key("together", fingerprint, *song) for song in songs]
        await self.load(keys)
        missing = []
        for i, k in enumerate(keys):
            if k not in self.saved:
                missing.append(i)
            elif self.saved[k]:
                found[i] = tuple((a, t, s) for a, t, s in self.saved[k])
        if self.local:
            return
        for start in range(0, len(missing), LOOKUP_ROWS):
            part = missing[start : start + LOOKUP_ROWS]
            await listening.lookup_songs([songs[i] for i in part])
            for i in part:
                answer, keep = await listening.similar_songs_kept([songs[i]], LOOKUP_ROWS)
                if answer:
                    found[i] = answer
                if keep and fingerprint == listening.token_fingerprint():
                    self.keep(keys[i], answer, SIMILAR_DAYS)

    async def artist_listeners(
        self,
        listening: ListenBrainz,
        songs: dict[str, tuple[str, str]],
        known: dict[str, str],
        result: dict[str, int],
    ) -> None:
        """One representative recording per unknown lead, one count per MusicBrainz ID."""
        ids = {lead: known[lead] for lead in songs if lead in known}
        keys = {lead: key("lead", lead, *song) for lead, song in songs.items() if lead not in ids}
        await self.load(list(keys.values()))
        ids.update({lead: self.saved[k] for lead, k in keys.items() if self.saved.get(k)})

        async def counts(artists: dict[str, str]) -> None:
            names = {artist: key("listeners", artist) for artist in artists.values()}
            await self.load(list(names.values()))
            for lead, artist in artists.items():
                if (value := self.saved.get(names[artist])) is not None:
                    result[lead] = value
            if self.local:
                return
            missing = [artist for artist, k in names.items() if k not in self.saved]
            for start in range(0, len(missing), LOOKUP_ROWS):
                found = await listening.artist_listeners(missing[start : start + LOOKUP_ROWS])
                for artist, value in found.items():
                    self.keep(names[artist], value, POPULAR_DAYS)
                for lead, artist in artists.items():
                    if (value := found.get(artist)) is not None:
                        result[lead] = value

        # Use the known IDs first so a slow name lookup cannot discard their counts.
        await counts(ids)
        if self.local:
            return
        missing = [lead for lead, k in keys.items() if k not in self.saved]
        for start in range(0, len(missing), LOOKUP_ROWS):
            batch = missing[start : start + LOOKUP_ROWS]
            matches = await listening.recording_leads(tuple(songs[lead] for lead in batch))
            found = {}
            for lead, match in zip(batch, matches, strict=True):
                artist = match[1] if match and match[0] == lead else ""
                self.keep(keys[lead], artist, POPULAR_DAYS)
                if artist:
                    found[lead] = artist
            await counts(found)

    async def popularity(
        self,
        listening: ListenBrainz,
        names: list[tuple[str, str]],
        result: dict[tuple[str, str], int],
    ) -> None:
        keys = {key("popularity", *pair): pair for pair in names}
        await self.load(list(keys))
        missing = []
        for k, pair in keys.items():
            if k in self.saved:
                result[pair] = self.saved[k]
            else:
                missing.append(k)
        if self.local:
            return
        for start in range(0, len(missing), LOOKUP_ROWS):
            batch = missing[start : start + LOOKUP_ROWS]
            counts = await listening.popularity([keys[k] for k in batch])
            for k, count in zip(batch, counts, strict=True):
                result[keys[k]] = count
                self.keep(k, count, POPULAR_DAYS)

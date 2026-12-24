"""Artist discographies saved in Shijhon's database for artist pages, and artists'
top songs (getTopSongs of an artist the library does not have) the same way.

A saved list answers an artist page at once; one older than the configured age still does,
and is refreshed in the background. Only an artist without a saved list waits for the
catalog. Other catalog answers keep the catalog's in-memory cache. Top songs share
the table (their keys say ``top``), and so do the lists a catalog item's radio is made of
(``views/radio.py``, keys that say ``radio``): no schema change.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from shijhon.catalog.model import (
    CatalogArtist,
    CatalogRelease,
    CatalogTrack,
    artist_data,
    artist_from_data,
    release_data,
    release_from_data,
    track_data,
    track_from_data,
)
from shijhon.store import Store

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Saved:
    releases: tuple[CatalogRelease, ...]
    fresh: bool


@dataclass(frozen=True)
class SavedSongs:
    songs: tuple[CatalogTrack, ...]
    fresh: bool
    seed_artist: str = ""  # song radio only, so a saved list needs no seed lookup


# A similar artist by name, with the catalog's artist of that name when it has one.
Named = tuple[str, CatalogArtist | None]


@dataclass(frozen=True)
class SavedArtists:
    artists: tuple[Named, ...]
    fresh: bool


def _named(item: Any) -> Named:
    artist = item.get("artist")
    return str(item["name"]), artist_from_data(artist) if artist else None


# The kind of every key of a radio's or an artist's similar artists' list (views/radio.py),
# right after its catalog scope ("<scope>:radio:..."): those are refreshed after their own
# age.
RADIO_KIND = "radio"
# A list saved with lookups left out (the catalog busy, failing or rate limited) is made
# again once it is this old, not on its next request: making a radio's list again costs
# about 50 catalog searches, and a catalog that just turned lookups away is asked again
# soon enough. (Radio makes nothing while it rests after a failure either.)
STALE_REMAKE_SECONDS = 1800.0


class Discographies:
    def __init__(
        self,
        store: Store,
        *,
        max_age_seconds: float,
        radio_max_age_seconds: float | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.max_age = max_age_seconds  # discographies and top songs
        # ... and the lists of radios and similar artists (None: the same).
        self.radio_max_age = radio_max_age_seconds
        self.clock = clock

    def _max_age(self, key: str) -> float:
        if self._radio(key) and self.radio_max_age is not None:
            return self.radio_max_age
        return self.max_age

    @staticmethod
    def _radio(key: str) -> bool:
        """Whether ``key`` is a radio's or an artist's similar artists' list."""
        parts = key.split(":", 2)  # (a scope holds no colon: "<key>.<region>")
        return len(parts) > 2 and parts[1] == RADIO_KIND

    async def get(self, key: str) -> Saved | None:
        found = await self._read(key, release_from_data, "release")
        return Saved(*found) if found is not None else None

    async def get_songs(self, key: str) -> SavedSongs | None:
        seed_artist = ""

        def song(item: dict[str, Any]) -> CatalogTrack:
            nonlocal seed_artist
            if not seed_artist and isinstance(item.get("seed_artist"), str):
                seed_artist = item["seed_artist"]
            return track_from_data(item)

        found = await self._read(key, song, "song")
        return SavedSongs(*found, seed_artist) if found is not None else None

    async def get_artists(self, key: str) -> SavedArtists | None:
        found = await self._read(key, _named, "artist")
        return SavedArtists(*found) if found is not None else None

    async def _read[T](
        self, key: str, read: Callable[[Any], T], what: str
    ) -> tuple[tuple[T, ...], bool] | None:
        """(the saved items, whether fresh), or None when nothing readable is saved."""
        row = await self.store.fetchone(
            "SELECT releases, fetched_at FROM discographies WHERE key = ?", [key]
        )
        if row is None:
            return None
        try:
            data = json.loads(row["releases"])
        except ValueError as exc:
            log.info("saved %s list unreadable: %s", what, type(exc).__name__)
            return None
        if not isinstance(data, list):
            return None
        items: list[T] = []
        for item in data:  # each on its own: one unreadable item costs only itself
            try:
                items.append(read(item))
            except Exception as exc:  # written by another version, or damaged
                log.info("a saved %s unreadable: %s", what, type(exc).__name__)
        if data and not items:
            return None  # nothing readable: as if not saved
        if not data and self._radio(key):
            return None  # a radio or similar artists of nothing: made again when asked
        # One that lost items is refreshed (in the background) like an old one.
        age = self.clock() - float(row["fetched_at"])
        fresh = len(items) == len(data) and age < self._max_age(key)
        return tuple(items), fresh

    async def fetched_at(self, key: str) -> float | None:
        """When the list under ``key`` was saved (None: nothing is saved)."""
        row = await self.store.fetchone("SELECT fetched_at FROM discographies WHERE key = ?", [key])
        return float(row["fetched_at"]) if row is not None else None

    async def get_name(self, key: str) -> str | None:
        """A name saved with ``save_name`` (a top song list's artist)."""
        row = await self.store.fetchone("SELECT releases FROM discographies WHERE key = ?", [key])
        try:
            name = json.loads(row["releases"]) if row is not None else None
        except ValueError:
            return None
        return name if isinstance(name, str) and name else None

    async def save_name(self, key: str, name: str) -> None:
        await self._write(key, name)

    async def save(self, key: str, releases: tuple[CatalogRelease, ...]) -> None:
        await self._write(key, [release_data(r) for r in releases])

    async def save_songs(
        self,
        key: str,
        songs: tuple[CatalogTrack, ...],
        *,
        stale: bool = False,
        seed_artist: str = "",
    ) -> None:
        """A list of songs. A radio of none is never saved: nothing known now may be known
        on the next request (what was saved before stays, refreshed as an old list).
        ``stale``: saved as incomplete (shown, and made again on a request once it is
        ``STALE_REMAKE_SECONDS`` old)."""
        if not songs and self._radio(key):
            return
        data = [track_data(t) for t in songs]
        if data and seed_artist:
            data[0]["seed_artist"] = seed_artist
        await self._write(key, data, stale=stale)

    async def save_artists(
        self, key: str, artists: tuple[Named, ...], *, stale: bool = False
    ) -> None:
        """A list of artists; similar artists of none never saved, as a radio of none."""
        if not artists and self._radio(key):
            return
        await self._write(
            key,
            [{"name": name, "artist": artist_data(a) if a else None} for name, a in artists],
            stale=stale,
        )

    async def forget(self, key: str) -> None:
        """The list saved under ``key`` as never saved."""
        await self.store.execute("DELETE FROM discographies WHERE key = ?", [key])

    async def forget_ending(self, part: str, ending: str) -> None:
        """Every list whose key holds ``part`` and ends in ``ending``, as never saved."""
        await self.store.execute(
            "DELETE FROM discographies WHERE instr(key, ?) > 0 AND substr(key, -length(?)) = ?",
            [part, ending, ending],
        )

    async def _write(
        self, key: str, items: list[dict[str, Any]] | str, *, stale: bool = False
    ) -> None:
        data = json.dumps(items)
        at = self.clock()
        if stale:  # (past its age once it is STALE_REMAKE_SECONDS old)
            at -= max(0.0, self._max_age(key) - STALE_REMAKE_SECONDS)
        await self.store.execute(
            "INSERT INTO discographies (key, releases, fetched_at) VALUES (?, ?, ?)"
            " ON CONFLICT (key) DO UPDATE SET releases = excluded.releases,"
            " fetched_at = excluded.fetched_at",
            [key, data, at],
        )

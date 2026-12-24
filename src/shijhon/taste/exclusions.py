"""Reversible exclusions from listening evidence, separate from hiding a song.

Playback reports identify songs, not the playlist they came from. Each playlist
choice therefore owns a snapshot of its songs. Overlapping choices are independent.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import anyio

from shijhon.playlists.model import PlaylistError, Track, music_key
from shijhon.store import Store
from shijhon.taste import library

if TYPE_CHECKING:
    import aiosqlite

    from shijhon.taste import Taste


@dataclass(frozen=True)
class Excluded:
    songs: frozenset[str] = frozenset()
    keys: frozenset[str] = frozenset()
    tracks: frozenset[str] = frozenset()
    albums: frozenset[str] = frozenset()
    tokens: frozenset[str] = frozenset()

    def excludes(self, song_id: str, artist: str, title: str) -> bool:
        # External scrobbles have names only. Native IDs and linked catalog
        # aliases are more precise and distinguish recordings with the same name.
        if song_id:
            return song_id in self.songs
        return bool(self.keys and music_key(artist, title) in self.keys)

    async def filter(self, listens: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not self.songs:
            return listens
        # Name-only histories can require normalizing years of imported plays.
        return await anyio.to_thread.run_sync(
            lambda: [
                row
                for row in listens
                if not self.excludes(row.get("id", ""), row["artist"], row["title"])
            ]
        )


async def current(
    store: Store, owner: str, library_id: str, *, individual: bool = False
) -> Excluded:
    rows = await store.fetchall(
        "SELECT token,song_id,recording,track_key,album_id FROM taste_excluded_songs"
        " WHERE owner_id=? AND (?=0 OR token IN (SELECT token FROM taste_exclusions"
        " WHERE owner_id=? AND kind='song'))",
        [owner, individual, owner],
    )
    if not rows:
        return Excluded()
    ids = {row["song_id"] for row in rows}
    keys = {row["recording"] for row in rows if row["recording"]}
    tracks = {row["track_key"] for row in rows if row["track_key"]}
    albums = {row["album_id"] for row in rows if row["album_id"]}
    await library.add_aliases(store, ids, albums)
    # Previously published tracks can outlive their catalog link.
    prior = await store.fetchall(
        "SELECT DISTINCT song_id,catalog_id FROM taste_exposures"
        " WHERE owner_id=? AND catalog_id<>'' AND"
        " (song_id IN (SELECT value FROM json_each(?))"
        " OR catalog_id IN (SELECT value FROM json_each(?)))",
        [owner, json.dumps(sorted(ids)), json.dumps(sorted(ids))],
    )
    for native, catalog in prior:
        ids.update((native, catalog))
    # A linked recording can be heard before the library index next refreshes.
    linked = await store.fetchall(
        "SELECT DISTINCT r.album_id FROM track_links l JOIN releases r ON r.ref=l.release_ref"
        " WHERE l.song_id IN (SELECT value FROM json_each(?))",
        [json.dumps(sorted(ids))],
    )
    albums.update(row[0] for row in linked if row[0])
    indexed = await store.fetchall(
        "SELECT song_id,track_key,album_id,artist,title FROM collection_tracks"
        " WHERE library_id=? AND (song_id IN (SELECT value FROM json_each(?))"
        " OR track_key IN (SELECT value FROM json_each(?)))",
        [library_id, json.dumps(sorted(ids)), json.dumps(sorted(tracks))],
    )
    for song, track, album, artist, title in indexed:
        if song:
            ids.add(song)
        if track:
            tracks.add(track)
        if album:
            albums.add(album)
        if artist and title:
            keys.add(music_key(artist, title))
    return Excluded(
        frozenset(ids),
        frozenset(keys),
        frozenset(tracks),
        frozenset(albums),
        frozenset(row["token"] for row in rows),
    )


async def _invalidate(db: aiosqlite.Connection, owner: str) -> None:
    # Derived values must not continue to seed new suggestions after a change.
    await db.execute("DELETE FROM taste_artists WHERE owner_id=?", [owner])
    await db.execute(
        "INSERT INTO taste_profiles(owner_id,due_at) VALUES(?,0) ON CONFLICT(owner_id)"
        " DO UPDATE SET computed_at=NULL,due_at=0",
        [owner],
    )
    await db.execute("DELETE FROM new_release_scores WHERE owner_id=?", [owner])
    await db.execute("UPDATE new_release_accounts SET next_at=0 WHERE owner_id=?", [owner])


class Exclusions:
    def __init__(
        self,
        store: Store,
        library_id: str,
        clock: Callable[[], float],
        changed: Callable[[str], Awaitable[None]],
    ) -> None:
        self.store, self.library_id = store, library_id
        self.clock, self.changed = clock, changed

    async def current(self, owner: str, *, individual: bool = False) -> Excluded:
        return await current(self.store, owner, self.library_id, individual=individual)

    async def choices(self, owner: str) -> list[dict[str, Any]]:
        rows = await self.store.fetchall(
            "SELECT x.token,x.kind,x.item_id,x.name,x.updated_at,COUNT(*) AS songs"
            " FROM taste_exclusions x JOIN taste_excluded_songs s USING(owner_id,token)"
            " WHERE x.owner_id=? GROUP BY x.token ORDER BY x.updated_at DESC, x.name",
            [owner],
        )
        return [dict(row) for row in rows]

    async def save(
        self,
        owner: str,
        kind: str,
        item: str,
        name: str,
        tracks: Sequence[Track],
        *,
        refresh: str = "",
        albums: dict[str, str] | None = None,
    ) -> str:
        """Save exactly one complete choice. Refresh requires its previous token."""
        if not tracks or not item or any(not t.id for t in tracks):
            raise PlaylistError("Choose a song or a playlist with songs.")
        if kind == "song" and item in (await self.current(owner, individual=True)).songs:
            return ""
        token = secrets.token_urlsafe(18)
        songs = {t.id: t.key for t in tracks}
        album_ids = dict(albums or {})
        indexed = await self.store.fetchall(
            "SELECT song_id,track_key,album_id FROM collection_tracks WHERE library_id=?"
            " AND song_id IN (SELECT value FROM json_each(?)) ORDER BY present",
            [self.library_id, json.dumps(sorted(songs))],
        )
        stable = {}
        for song, key, album in indexed:
            stable[song] = key
            if album:
                album_ids[song] = album
        async with self.store.transaction() as db:
            if await db.execute_fetchall("SELECT 1 FROM taste_removed WHERE owner_id=?", [owner]):
                raise PlaylistError("Sign in again before changing exclusions.")
            if refresh:
                removed = await db.execute(
                    "DELETE FROM taste_exclusions WHERE owner_id=? AND kind='playlist'"
                    " AND item_id=? AND token=?",
                    [owner, item, refresh],
                )
                if not removed.rowcount:
                    raise PlaylistError("This exclusion changed. Reload the page and try again.")
            added = await db.execute(
                "INSERT INTO taste_exclusions(owner_id,token,kind,item_id,name,updated_at)"
                " VALUES(?,?,?,?,?,?) ON CONFLICT(owner_id,kind,item_id) DO NOTHING",
                [owner, token, kind, item, name[:650], self.clock()],
            )
            if not added.rowcount:
                return ""
            await db.executemany(
                "INSERT INTO taste_excluded_songs"
                " (owner_id,token,song_id,recording,track_key,album_id)"
                " VALUES(?,?,?,?,?,?)",
                [
                    (owner, token, s, k, stable.get(s, ""), album_ids.get(s, ""))
                    for s, k in songs.items()
                ],
            )
            await _invalidate(db, owner)
        await self.changed(owner)
        return token

    async def undo(self, owner: str, token: str) -> bool:
        async with self.store.transaction() as db:
            deleted = await db.execute(
                "DELETE FROM taste_exclusions WHERE owner_id=? AND token=?",
                [owner, token],
            )
            if not deleted.rowcount:
                return False
            await _invalidate(db, owner)
        await self.changed(owner)
        return True


async def exclude_song(taste: Taste, owner: str, track: Track) -> tuple[str, str]:
    token = await taste.exclusions.save(
        owner,
        "song",
        track.id,
        f"{track.title} · {track.artist}",
        [track],
    )
    if not token:
        return "This song is already excluded from your taste.", ""
    return "Plays and skips of this song no longer shape your taste.", token


async def undo_exclusion(taste: Taste, owner: str, token: str) -> bool:
    return await taste.exclusions.undo(owner, token)

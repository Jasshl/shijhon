# ruff: noqa: S608 -- SQL identifiers and placeholders are constants; values are bound.
"""What the taste model reads of the library index (``collection_tracks``): each song's
artists, album, album artists, length and genres, and the albums a person keeps whole -
local reads, never Navidrome."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from sqlite3 import Row
from typing import TYPE_CHECKING, Any

from shijhon.catalog.model import CatalogRef
from shijhon.collection.policy import kept_albums
from shijhon.matching.normalize import artist_names, fold
from shijhon.store import Store
from shijhon.taste.tuning import KEPT_ALBUM_MIN_SONGS
from shijhon.views.ids import CatalogId, album_id, song_id

if TYPE_CHECKING:
    from shijhon.playlists.model import Track
    from shijhon.taste.steering import Hidden

CHUNK = 500

Artist = tuple[str, str]  # Navidrome's artist ID, name


def artist_aliases(artists: Iterable[Artist]) -> dict[str, str]:
    """Map a name-only artist to its native ID. An empty value marks a homonym."""
    aliases: dict[str, str] = {}
    for ident, name in artists:
        if not name or not ident or ident.startswith(("name:", "sh.ar.")):
            continue
        key = "name:" + fold(name)
        if aliases.setdefault(key, ident) != ident:
            aliases[key] = ""
    return aliases


@dataclass(frozen=True)
class Song:
    song_id: str
    album_id: str
    artists: tuple[Artist, ...]  # the song's artists, its lead artist first
    album_artists: tuple[Artist, ...]
    duration: float  # seconds; 0: unknown
    genres: tuple[str, ...]

    @property
    def lead(self) -> str:
        return self.artists[0][0] if self.artists else ""


def _people(value: Any) -> list[Artist]:
    found: list[Artist] = []
    for item in value if isinstance(value, list) else []:
        if isinstance(item, dict) and item.get("id") and item.get("name"):
            artist = (str(item["id"]), str(item["name"]))
            if artist not in found:
                found.append(artist)
    return found


def song_from_row(song_id: str, album_id: str, artist_id: str, artist: str, metadata: str) -> Song:
    """A song as the library index keeps it: the artists Navidrome credits it with (its
    participants), else the one it names."""
    try:
        data = json.loads(metadata) if metadata else {}
    except ValueError:
        data = {}
    data = data if isinstance(data, dict) else {}
    participants = data.get("participants")
    participants = participants if isinstance(participants, dict) else {}
    artists = _people(participants.get("artist")) or _people(data.get("artists"))
    lead = str(data.get("artistId") or artist_id)
    if not artists and lead and not lead.startswith("name:"):
        artists = [(lead, artist)]
    # The lead artist (Navidrome's ``artistId``) first, as the song's own credit has it.
    artists.sort(key=lambda a: a[0] != lead)
    album_artists = _people(participants.get("albumartist")) or _people(data.get("albumArtists"))
    if not album_artists and data.get("albumArtistId") and data.get("albumArtist"):
        album_artists = [(str(data["albumArtistId"]), str(data["albumArtist"]))]
    genres = [
        str(g["name"])
        for g in data.get("genres") or []
        if isinstance(g, dict) and isinstance(g.get("name"), str)
    ]
    if not genres and isinstance(data.get("genre"), str) and data["genre"]:
        genres = [data["genre"]]
    duration = data.get("duration")
    return Song(
        song_id,
        album_id,
        tuple(artists),
        tuple(album_artists),
        float(duration) if isinstance(duration, (int, float)) else 0.0,
        tuple(genres),
    )


async def songs(store: Store, library_id: str, ids: Iterable[str]) -> dict[str, Song]:
    """The library's present songs among these IDs."""
    unique = sorted(set(ids))
    found: dict[str, Song] = {}
    for start in range(0, len(unique), CHUNK):
        chunk = unique[start : start + CHUNK]
        marks = ",".join("?" * len(chunk))
        rows = await store.fetchall(
            "SELECT song_id, album_id, artist_id, artist, duration, metadata"
            f" FROM collection_tracks WHERE library_id=? AND present=1 AND song_id IN ({marks})",
            [library_id, *chunk],
        )
        for row in rows:
            song = song_from_row(
                str(row["song_id"]),
                str(row["album_id"]),
                str(row["artist_id"]),
                str(row["artist"]),
                str(row["metadata"]),
            )
            if not song.duration and row["duration"]:
                song = Song(
                    song.song_id,
                    song.album_id,
                    song.artists,
                    song.album_artists,
                    float(row["duration"]),
                    song.genres,
                )
            found[song.song_id] = song
    return found


async def album_artists(
    store: Store, library_id: str, ids: Iterable[str]
) -> dict[str, list[Artist]]:
    """The album artists of these albums of the library."""
    unique = sorted(set(ids))
    found: dict[str, list[Artist]] = {}
    for start in range(0, len(unique), CHUNK):
        chunk = unique[start : start + CHUNK]
        marks = ",".join("?" * len(chunk))
        rows = await store.fetchall(
            "SELECT album_id, MIN(song_id) AS song_id, MIN(artist_id) AS artist_id,"
            " MIN(artist) AS artist, MIN(metadata) AS metadata FROM collection_tracks"
            f" WHERE library_id=? AND present=1 AND album_id IN ({marks}) GROUP BY album_id",
            [library_id, *chunk],
        )
        for row in rows:
            song = song_from_row(
                str(row["song_id"]), str(row["album_id"]), str(row["artist_id"]),
                str(row["artist"]), str(row["metadata"]),
            )  # fmt: skip
            found[song.album_id] = list(song.album_artists or song.artists[:1])
    return found


async def kept_whole(store: Store, owner: str, library_id: str) -> dict[str, list[Artist]]:
    """The albums the person's Your library keeps whole (``collection.policy.kept_albums``)
    with at least ``KEPT_ALBUM_MIN_SONGS`` songs, each with its album artists. A read that
    may pass over much of the library: on a snapshot of its own."""
    kept = kept_albums(owner, library_id)
    found: dict[str, list[Artist]] = {}
    async with store.snapshot() as db:
        cursor = await db.execute(
            "SELECT album_id, MIN(song_id), MIN(artist_id), MIN(artist), MIN(metadata)"
            " FROM collection_tracks WHERE library_id=? AND present=1"
            f" AND album_id IN ({kept.sql}) GROUP BY album_id HAVING COUNT(*) >= ?",
            [library_id, *kept.params, KEPT_ALBUM_MIN_SONGS],
        )
        for row in await cursor.fetchall():
            song = song_from_row(str(row[1]), str(row[0]), str(row[2]), str(row[3]), str(row[4]))
            artists = list(song.album_artists or song.artists[:1])
            if artists:
                found[song.album_id] = artists
    return found


async def hidden_names(
    store: Store,
    library_id: str,
    owner: str,
    artists: frozenset[str],
) -> set[str]:
    """Cross the catalog/library boundary even for a one-star artist without an
    explicit hide. A native artist's own credit takes precedence over a joined one."""
    if not artists:
        return set()
    names = {ident[5:] for ident in artists if ident.startswith("name:")}
    ids = json.dumps(sorted(artists))
    rows = await store.fetchall(
        "SELECT item_id, name FROM taste_steering WHERE owner_id=? AND kind='artist'"
        " AND action='hide' AND undone_at IS NULL UNION ALL"
        " SELECT artist_id, name FROM taste_artists WHERE owner_id=?"
        " AND artist_id IN (SELECT value FROM json_each(?))",
        [owner, owner, ids],
    )
    known = {str(r[0]): str(r[1]) for r in rows if r[1] and r[1] != r[0]}
    missing = artists.difference(known)
    if missing:
        rows = await store.fetchall(
            "SELECT song_id, album_id, artist_id, artist, metadata FROM collection_tracks"
            " WHERE library_id=? AND present=1 AND artist_id IN (SELECT value FROM json_each(?))"
            " GROUP BY artist_id",
            [library_id, json.dumps(sorted(missing))],
        )
        for row in rows:
            song = song_from_row(*row)
            known.update((i, n) for i, n in song.artists + song.album_artists if i in missing)
    names.update(fold(name) for name in known.values() if fold(name))
    return names


async def hidden_tracks(
    store: Store,
    library_id: str,
    hidden: Hidden,
    tracks: Sequence[Track],
) -> set[str]:
    """Map resolved song IDs both ways through the existing library links in batches."""
    by_ref = {
        str(cid.ref): track.id
        for track in tracks
        if (cid := CatalogId.parse(track.id)) is not None and cid.kind == "tr"
    }
    native = {s.id for s in tracks if not s.id.startswith("sh.")}
    rows = await store.fetchall(
        "SELECT l.track_ref, l.song_id, l.release_ref, r.album_id FROM track_links l"
        " JOIN releases r ON r.ref=l.release_ref"
        " WHERE l.track_ref IN (SELECT value FROM json_each(?))"
        " OR l.song_id IN (SELECT value FROM json_each(?))",
        [json.dumps(sorted(by_ref)), json.dumps(sorted(native))],
    )
    linked: dict[str, str] = {}
    excluded = set(hidden.songs)
    for row in rows:
        native_id = str(row["song_id"])
        catalog_id = song_id(CatalogRef.parse(row["track_ref"]))
        linked[catalog_id] = native_id
        if (
            native_id in hidden.songs
            or catalog_id in hidden.songs
            or row["album_id"] in hidden.albums
            or album_id(CatalogRef.parse(row["release_ref"])) in hidden.albums
        ):
            excluded.update((native_id, catalog_id))
    metadata = await songs(store, library_id, native.union(linked.values()))
    found: set[str] = set()
    for track in tracks:
        native_id = linked.get(track.id, track.id)
        song = metadata.get(native_id)
        if (
            track.id in excluded
            or native_id in excluded
            or (
                song
                and hidden.hides(
                    native_id, song.album_id, (i for i, _ in song.artists + song.album_artists)
                )
            )
            or (
                track.release
                and ":" in track.release
                and album_id(CatalogRef.parse(track.release)) in hidden.albums
            )
            or (
                hidden.artist_names and hidden.artist_names.intersection(artist_names(track.artist))
            )
        ):
            found.add(track.id)
    return found


Fetch = Callable[[str, list[str]], Awaitable[Iterable[Row]]]


async def song_links(fetch: Fetch, ids: Iterable[str]) -> dict[str, str]:
    """All catalog IDs for these library songs, including siblings of a catalog ID."""
    songs = sorted(ids)
    if not songs:
        return {}
    refs = [str(cid.ref) for ident in songs if (cid := CatalogId.parse(ident)) and cid.kind == "tr"]
    rows = await fetch(
        "SELECT track_ref,song_id FROM track_links WHERE song_id IN"
        " (SELECT value FROM json_each(?) UNION SELECT song_id FROM track_links"
        " WHERE track_ref IN (SELECT value FROM json_each(?)))",
        [json.dumps(songs), json.dumps(refs)],
    )
    return {song_id(CatalogRef.parse(r[0])): str(r[1]) for r in rows}


async def expand_songs(fetch: Fetch, ids: set[str]) -> None:
    links = await song_links(fetch, ids)
    ids.update(links)
    ids.update(links.values())


async def add_aliases(store: Store, hidden_songs: set[str], hidden_albums: set[str]) -> None:
    """Expand hidden IDs once for radio, which cannot wait for an alias lookup."""
    await expand_songs(store.fetchall, hidden_songs)
    if not hidden_albums:
        return
    refs = [str(cid.ref) for ident in hidden_albums if (cid := CatalogId.parse(ident)) is not None]
    rows = await store.fetchall(
        "SELECT ref, album_id FROM releases WHERE ref IN"
        " (SELECT value FROM json_each(?)) OR album_id IN (SELECT value FROM json_each(?))",
        [json.dumps(refs), json.dumps(sorted(hidden_albums))],
    )
    for row in rows:
        hidden_albums.update((album_id(CatalogRef.parse(row[0])), str(row[1])))

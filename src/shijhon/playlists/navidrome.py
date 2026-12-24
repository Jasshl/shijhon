"""Navidrome's own answers for an account, read as that account with its saved sign-in:
what it played, for its listening history, and the songs Navidrome lists as similar to a
song of the library (from Navidrome's own agents), for its similar songs.

**Plays.** Navidrome's API gives, for each account, a song's play count (over all time)
and its last play, not each play. Shijhon reads the albums the account played within the
history's days (``getAlbumList2`` by last play, a page of ``ALBUM_PAGE``), and their songs
(``getAlbum``, one request an album, ``AT_ONCE`` at a time): each song last played within
those days is one entry at its last play, weighing as many plays as its count. The read
stops after ``PLAYED_ALBUMS`` albums or ``PLAYS_SECONDS``, keeping the most recently played
albums read by then, and says that it is not complete (:class:`Plays`). Nothing of it is
saved. (Navidrome's own log of each play is in its database, which Shijhon reads only
through the usage export, made without user IDs.)

**Similar songs.** Navidrome's ``getSimilarSongs2`` of the library's song: its agents'
similar songs that the library has. A song named by its artist and title is found with a
search first; one the library lacks has none. Shijhon never asks Navidrome's agents (or
their services) itself.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

import anyio

from shijhon.matching.normalize import fold
from shijhon.playlists.client import OwnerAuthorization, OwnerClient
from shijhon.playlists.model import PlaylistError, UpstreamUnavailable, is_text

ALBUM_PAGE = 500  # Navidrome's most albums in one list
PLAYED_ALBUMS = 300  # albums whose songs are read at most, the most recently played first
AT_ONCE = 6  # albums read at the same time
PLAYS_SECONDS = 8.0  # the whole read at most: within an agent's call and a mix's run
SEARCHED = 20  # songs of a search looked at to find a song by its names


def played_at(value: Any) -> float | None:
    """A time as Navidrome writes it (ISO 8601), as Unix time; None when there is none."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _entries(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, dict):
        return [value]
    return [x for x in value if isinstance(x, dict)] if isinstance(value, list) else []


def _name(value: Any) -> str:
    name = " ".join(str(value or "").split())[:300]
    return name if is_text(name) else ""


def _song(entry: dict[str, Any]) -> dict[str, Any] | None:
    artist, title = _name(entry.get("artist")), _name(entry.get("title"))
    if not artist or not title:
        return None
    try:
        duration = max(0, int(entry.get("duration") or 0))
    except (TypeError, ValueError):
        duration = 0
    return {
        "id": str(entry.get("id") or ""),
        "artist": artist,
        "title": title,
        "album": _name(entry.get("album")),
        "duration": duration,
    }


class Plays(list[dict[str, Any]]):
    """The songs an account played lately, and whether every played album was read
    (``complete``: False when the read stopped at its limit of albums or time)."""

    complete = True


def is_complete(listens: list[dict[str, Any]]) -> bool:
    """Whether a listening history was read whole (only Navidrome's plays can stop short)."""
    return bool(getattr(listens, "complete", True))


class NavidromeOwn:
    def __init__(self, client: OwnerClient) -> None:
        self.client = client

    async def _call(
        self, connection: OwnerAuthorization, method: str, params: list[tuple[str, str]]
    ) -> dict[str, Any]:
        try:
            return await self.client.call(connection, method, params)
        except UpstreamUnavailable:
            raise PlaylistError("Navidrome did not answer. Try again later.") from None

    async def plays(
        self,
        connection: OwnerAuthorization,
        since: float,
        *,
        authorize: Callable[[], Awaitable[None]] | None = None,
    ) -> Plays:
        """The songs the account last played since ``since``, the last played first: artist,
        title, album, ``at`` (its last play) and ``plays`` (its play count over all time)."""
        deadline = time.monotonic() + PLAYS_SECONDS
        library = str(self.client.native.library_id)
        albums: list[str] = []
        complete = True
        for offset in range(0, PLAYED_ALBUMS + 1, ALBUM_PAGE):
            reply: dict[str, Any] = {}
            with anyio.move_on_after(max(0.0, deadline - time.monotonic())):
                reply = await self._call(
                    connection,
                    "getAlbumList2",
                    [
                        ("type", "recent"),
                        ("size", str(ALBUM_PAGE)),
                        ("offset", str(offset)),
                        ("musicFolderId", library),
                    ],
                )
            if not reply:
                if not albums:
                    raise PlaylistError("Navidrome did not answer in time. Try again later.")
                complete = False
                break
            listed = reply.get("albumList2")
            page = _entries(listed.get("album") if isinstance(listed, dict) else None)
            older = False
            for album in page:
                at = played_at(album.get("played"))
                if at is None or at < since:
                    older = True
                    break
                if album.get("id"):
                    albums.append(str(album["id"]))
            if older or len(page) < ALBUM_PAGE:
                break
        wanted = list(dict.fromkeys(albums))
        if len(wanted) > PLAYED_ALBUMS:
            wanted, complete = wanted[:PLAYED_ALBUMS], False
        read: dict[int, list[dict[str, Any]]] = {}
        limiter = anyio.CapacityLimiter(AT_ONCE)

        async def songs_of(at_rank: int, ident: str) -> None:
            async with limiter:
                if authorize:
                    await authorize()
                reply = await self._call(connection, "getAlbum", [("id", ident)])
            album = reply.get("album")
            read[at_rank] = _entries(album.get("song") if isinstance(album, dict) else None)

        with anyio.move_on_after(max(0.0, deadline - time.monotonic())) as waiting:
            async with anyio.create_task_group() as group:
                for rank, ident in enumerate(wanted):
                    group.start_soon(songs_of, rank, ident)
        if waiting.cancel_called:
            complete = False
        found: dict[str, dict[str, Any]] = {}
        for rank in sorted(read):
            for entry in read[rank]:
                at = played_at(entry.get("played"))
                count = entry.get("playCount")
                song = _song(entry)
                if (
                    song is None
                    or at is None
                    or at < since
                    or not isinstance(count, int)
                    or isinstance(count, bool)
                    or count <= 0
                ):
                    continue
                key = song["id"] or f"{rank}:{len(found)}"
                found[key] = {**song, "at": int(at), "plays": count}
        plays = Plays(sorted(found.values(), key=lambda s: -s["at"]))
        plays.complete = complete
        return plays

    async def song_id(self, connection: OwnerAuthorization, artist: str, title: str) -> str | None:
        """The library's song of this artist and title (case and accents aside), if any."""
        reply = await self._call(
            connection,
            "search3",
            [
                ("query", f"{artist} {title}"),
                ("songCount", str(SEARCHED)),
                ("albumCount", "0"),
                ("artistCount", "0"),
            ],
        )
        result = reply.get("searchResult3")
        for entry in _entries(result.get("song") if isinstance(result, dict) else None):
            if fold(str(entry.get("artist") or "")) == fold(artist) and fold(
                str(entry.get("title") or "")
            ) == fold(title):
                return str(entry.get("id") or "") or None
        return None

    async def artist_id(self, connection: OwnerAuthorization, name: str) -> str:
        """A single exact match for a named seed missing from the listener's profile."""
        reply = await self._call(
            connection,
            "search3",
            [("query", name), ("artistCount", "10"), ("albumCount", "0"), ("songCount", "0")],
        )
        found = reply.get("searchResult3")
        rows = _entries(found.get("artist") if isinstance(found, dict) else None)
        matches = {
            entry["id"]
            for entry in rows[:10]
            if isinstance(entry.get("id"), str)
            and entry["id"] not in ("", "-1")
            and fold(_name(entry.get("name"))) == fold(name)
        }
        return matches.pop() if len(matches) == 1 else ""

    async def similar_artists(
        self, connection: OwnerAuthorization, ident: str, limit: int
    ) -> list[str]:
        """Navidrome may supply a name without a library ID for a new artist."""
        reply = await self._call(
            connection,
            "getArtistInfo2",
            [("id", ident), ("count", str(limit)), ("includeNotPresent", "true")],
        )
        info = reply.get("artistInfo2")
        rows = _entries(info.get("similarArtist") if isinstance(info, dict) else None)
        return [
            name
            for row in rows
            if isinstance(row.get("name"), str) and (name := _name(row["name"]))
        ][:limit]

    async def similar(
        self,
        connection: OwnerAuthorization,
        artist: str,
        title: str,
        limit: int,
        ident: str = "",
    ) -> list[dict[str, Any]]:
        """The songs Navidrome lists as similar to this one (``ident``: its library ID,
        when known), the most similar first; none for a song the library lacks."""
        ident = ident or await self.song_id(connection, artist, title) or ""
        if not ident:
            return []
        reply = await self._call(
            connection, "getSimilarSongs2", [("id", ident), ("count", str(limit))]
        )
        listed = reply.get("similarSongs2")
        entries = _entries(listed.get("song") if isinstance(listed, dict) else None)
        songs = [_song(entry) for entry in entries]
        return [s for s in songs if s is not None and s["id"] != ident][:limit]

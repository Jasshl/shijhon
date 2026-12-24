"""Shijhon's own calls to Navidrome, as its service account (a Navidrome admin).

Two APIs are used:

- Subsonic, for scans (``startScan`` with folder targets, ``getScanStatus``) and reads;
- Navidrome's native API (the one its web UI uses), for exact file-to-song mapping: its
  song resource carries the path relative to the library root and can be filtered by path
  prefix. It is not a public contract, so the canary suite covers it on every upgrade.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from urllib.parse import quote

import anyio
import httpx

from shijhon.navidrome import connect


class NavidromeError(RuntimeError):
    """A failed call to Navidrome. Messages never contain URLs (they carry credentials).
    ``unsent``: the native request never reached Navidrome (no connection, no sign-in).
    ``error``: the native API's own JSON error message, when it gave one."""

    def __init__(
        self,
        message: str,
        code: int | None = None,
        status: int | None = None,
        *,
        unsent: bool = False,
        error: str = "",
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        self.unsent = unsent
        self.error = error


def _native_error(response: httpx.Response) -> str:
    """The native API's JSON error (``{"error": "..."}``), or "" for any other answer."""
    if not response.headers.get("content-type", "").startswith("application/json"):
        return ""
    try:
        body = response.json()
    except ValueError:
        return ""
    error = body.get("error") if isinstance(body, dict) else None
    return error[:500] if isinstance(error, str) else ""


class ServiceRefused(NavidromeError):
    """Navidrome refused the service account itself: a wrong name or password (401 or 403
    at sign-in), or an account that is no admin. Asking again changes nothing until the
    configuration or the account is put right."""


class NavidromeService:
    def __init__(
        self,
        base_url: str,
        user: str,
        password: str,
        *,
        client_name: str = "shijhon",
        library_id: int = 1,
        timeout: float = 30.0,
        socket: Path | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.user, self._password = user, password
        self.client_name = client_name
        self.library_id = library_id
        self.socket = socket
        self.http = connect.async_client(socket, timeout=timeout)
        self._jwt: str | None = None
        self._login_lock = anyio.Lock()

    async def aclose(self) -> None:
        await self.http.aclose()

    # --- Subsonic --------------------------------------------------------------------

    def _auth(self) -> list[tuple[str, str]]:
        salt = secrets.token_hex(8)
        token = hashlib.md5((self._password + salt).encode()).hexdigest()  # noqa: S324 - Subsonic
        return [
            ("u", self.user),
            ("t", token),
            ("s", salt),
            ("v", "1.16.1"),
            ("c", self.client_name),
            ("f", "json"),
        ]

    async def subsonic(self, method: str, params: Iterable[tuple[str, str]] = ()) -> dict[str, Any]:
        try:
            response = await self.http.get(
                f"{self.base_url}/rest/{method}", params=[*self._auth(), *params]
            )
        except httpx.HTTPError as exc:
            raise NavidromeError(f"{method}: {type(exc).__name__}") from None
        if response.status_code != 200:
            raise NavidromeError(
                f"{method}: HTTP {response.status_code}", status=response.status_code
            )
        try:
            body: dict[str, Any] = response.json()["subsonic-response"]
        except (ValueError, KeyError, TypeError):
            raise NavidromeError(f"{method}: not a Subsonic response") from None
        if body.get("status") != "ok":
            error = body.get("error") or {}
            raise NavidromeError(f"{method}: {error.get('message')}", error.get("code"))
        return body

    async def start_scan(self, folders: Iterable[str], *, full: bool = False) -> dict[str, Any]:
        params = [("fullScan", "true" if full else "false")]
        params += [("target", f"{self.library_id}:{folder}") for folder in folders]
        status: dict[str, Any] = (await self.subsonic("startScan", params))["scanStatus"]
        return status

    async def scan_status(self) -> dict[str, Any]:
        status: dict[str, Any] = (await self.subsonic("getScanStatus"))["scanStatus"]
        return status

    async def album(self, album_id: str) -> dict[str, Any]:
        album: dict[str, Any] = (await self.subsonic("getAlbum", [("id", album_id)]))["album"]
        return album

    # --- native API ------------------------------------------------------------------

    async def _login(self) -> str:
        async with self._login_lock:
            if self._jwt is None:
                try:
                    response = await self.http.post(
                        f"{self.base_url}/auth/login",
                        json={"username": self.user, "password": self._password},
                    )
                except httpx.HTTPError as exc:
                    raise NavidromeError(
                        f"service login: {type(exc).__name__}", unsent=True
                    ) from None
                if response.status_code in (401, 403):
                    raise ServiceRefused(
                        f"service login failed ({response.status_code})",
                        status=response.status_code,
                        unsent=True,
                    )
                if response.status_code != 200:
                    raise NavidromeError(
                        f"service login failed ({response.status_code})", unsent=True
                    )
                body = response.json()
                if not body.get("isAdmin"):
                    raise ServiceRefused("the Shijhon service account must be a Navidrome admin")
                self._jwt = body["token"]
            assert self._jwt is not None
            return self._jwt

    async def sign_in(self) -> None:
        """Make sure the service account is signed in to Navidrome's native API (a sign-in
        only when none is at hand). Raises ``ServiceRefused`` when Navidrome refuses it,
        else ``NavidromeError``."""
        await self._login()

    def forget_sign_in(self) -> None:
        """The next native call signs in anew (and checks the account again)."""
        self._jwt = None

    async def native(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        """Navidrome's native API as the service account. ``path`` must already be quoted
        (use :func:`segment` for IDs that come from requests)."""
        for attempt in range(2):
            token = await self._login()
            try:
                response = await self.http.request(
                    method,
                    f"{self.base_url}/api/{path}",
                    headers={"x-nd-authorization": f"Bearer {token}"},
                    **kwargs,
                )
            except httpx.HTTPError as exc:
                # (no connection made: the request was never sent)
                unsent = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))
                raise NavidromeError(
                    f"native {method}: {type(exc).__name__}", unsent=unsent
                ) from None
            if response.status_code == 401 and attempt == 0:
                self._jwt = None
                continue
            refreshed = response.headers.get("x-nd-authorization", "")
            if refreshed.startswith("Bearer "):
                self._jwt = refreshed.removeprefix("Bearer ")
            if response.status_code >= 400:
                raise NavidromeError(
                    f"native {method}: HTTP {response.status_code}",
                    status=response.status_code,
                    error=_native_error(response),
                )
            return response
        raise NavidromeError("native API authentication failed", unsent=True)

    async def native_json(self, method: str, path: str, **kwargs: Any) -> Any:
        response = await self.native(method, path, **kwargs)
        try:
            return response.json()
        except ValueError:
            raise NavidromeError(f"native {method}: not JSON") from None

    async def songs_under(self, folder: str) -> list[dict[str, Any]]:
        """Songs whose library-relative path is inside ``folder`` (present or missing)."""
        prefix = folder.rstrip("/") + "/"
        songs: list[dict[str, Any]] = []
        start = 0
        while True:
            page = await self.native_json(
                "GET",
                "song",
                params={
                    "path": prefix,
                    "library_id": self.library_id,
                    "_start": start,
                    "_end": start + 500,
                    "_sort": "path",
                    "_order": "ASC",
                },
            )
            if not isinstance(page, list):
                raise NavidromeError("native song list: unexpected answer")
            # The filter is a SQL LIKE prefix; re-check exactly.
            songs += [s for s in page if s.get("path", "").startswith(prefix)]
            if len(page) < 500:
                return songs
            start += 500

    async def album_ids(self) -> list[str]:
        """Every present album of the library, most recently added first."""
        return [ident for ident, _, _ in await self.album_counts()]

    async def album_counts(self) -> list[tuple[str, int, int | None]]:
        """Every present album of the library, most recently added first: its ID, its
        number of songs and the track total its files carry (if any)."""
        found: dict[str, tuple[str, int, int | None]] = {}
        start = 0
        while True:
            page = await self.native_json(
                "GET",
                "album",
                params={
                    "library_id": self.library_id,
                    "missing": "false",
                    "_start": start,
                    "_end": start + 500,
                    "_sort": "recently_added",
                    "_order": "DESC",
                },
            )
            if not isinstance(page, list):
                raise NavidromeError("native album list: unexpected answer")
            for album in page:
                if isinstance(album, dict) and album.get("id"):
                    ident = str(album["id"])
                    found.setdefault(ident, (ident, _count(album.get("songCount")), _total(album)))
            if len(page) < 500:
                return list(found.values())  # a page boundary may repeat one
            start += 500

    async def songs_of_album(self, album_id: str) -> list[dict[str, Any]]:
        songs = await self.native_json(
            "GET",
            "song",
            params={"album_id": album_id, "_start": 0, "_end": 5000, "_sort": "path"},
        )
        if not isinstance(songs, list):
            raise NavidromeError("native song list: unexpected answer")
        return [s for s in songs if isinstance(s, dict)]

    async def song(self, song_id: str) -> dict[str, Any] | None:
        try:
            song = await self.native_json("GET", f"song/{segment(song_id)}")
        except NavidromeError as exc:
            if exc.status == 404:
                return None
            raise
        return song if isinstance(song, dict) else None

    async def playlist_song_ids(self, playlist_id: str) -> list[str]:
        return await self.archive_song_ids("playlist", playlist_id)

    async def archive_song_ids(self, kind: str, ident: str) -> list[str]:
        """Read the whole archive in bounded pages, checking totals and entry IDs.

        Keep playlist order and repeated recordings; playlist entry IDs identify
        positions, not songs. No partial listing is used to approve an archive.
        """
        if kind == "playlist":
            path, params, key = (
                f"playlist/{segment(ident)}/tracks",
                {"_sort": "id", "_order": "ASC"},
                "mediaFileId",
            )
        elif kind == "album":
            path, params, key = "song", {"album_id": ident, "_sort": "id", "_order": "ASC"}, "id"
        else:
            raise NavidromeError("archive: unsupported resource")
        songs: list[str] = []
        seen: set[str] = set()
        expected: int | None = None
        page_size = 5000
        while True:
            response = await self.native(
                "GET", path, params={**params, "_start": len(songs), "_end": len(songs) + page_size}
            )
            total = response.headers.get("x-total-count", "")
            if not re.fullmatch(r"[0-9]{1,19}", total) or int(total) > 2**63 - 1:
                raise NavidromeError("archive: complete listing unavailable")
            if expected is not None and int(total) != expected:
                raise NavidromeError("archive: listing changed")
            expected = int(total)
            try:
                entries = response.json()
            except ValueError:
                raise NavidromeError("archive: not JSON") from None
            if (
                not isinstance(entries, list)
                or len(entries) > page_size
                or len(songs) + len(entries) > expected
                or (not entries and len(songs) < expected)
            ):
                raise NavidromeError("archive: incomplete listing")
            for entry in entries:
                song = entry.get(key) if isinstance(entry, dict) else None
                entry_id = entry.get("id") if isinstance(entry, dict) else None
                if (
                    not isinstance(song, str)
                    or not song
                    or type(entry_id) not in (str, int)
                    or not str(entry_id)
                    or str(entry_id) in seen
                ):
                    raise NavidromeError("archive: unreadable or repeated entry")
                seen.add(str(entry_id))
                songs.append(song)
            if len(songs) == expected:
                return songs

    async def share(self, share_id: str) -> dict[str, Any] | None:
        share = await self.native_json("GET", f"share/{segment(share_id)}")
        return share if isinstance(share, dict) else None

    async def artist_album_ids(self, artist_id: str) -> list[str]:
        try:
            artist = (await self.subsonic("getArtist", [("id", artist_id)]))["artist"]
        except (NavidromeError, KeyError):
            return []
        return [str(a["id"]) for a in artist.get("album", []) if isinstance(a, dict)]

    async def artists(self) -> list[dict[str, Any]]:
        """Every present artist of the library, with what Navidrome says of its picture
        (``imageAbsent``, ``uploadedImage``, ``largeImageUrl``)."""
        return await self._pages("artist", {"library_id": self.library_id, "missing": "false"})

    async def artist(self, artist_id: str) -> dict[str, Any] | None:
        try:
            artist = await self.native_json("GET", f"artist/{segment(artist_id)}")
        except NavidromeError as exc:
            if exc.status == 404:
                return None
            raise
        return artist if isinstance(artist, dict) else None

    async def every_artist_song(self, artist_id: str) -> list[dict[str, Any]]:
        """Every song of the library crediting the artist (as an artist or album artist),
        page by page (``artist_songs`` reads only the first page)."""
        return await self._pages(
            "song", {"artists_id": artist_id, "library_id": self.library_id, "missing": "false"}
        )

    async def artist_songs(self, artist_id: str, limit: int = 500) -> list[dict[str, Any]]:
        """Songs of the library crediting the artist (as an artist or album artist), the
        first ``limit`` by title."""
        songs = await self.native_json(
            "GET",
            "song",
            params={
                "artists_id": artist_id,
                "library_id": self.library_id,
                "missing": "false",
                "_start": 0,
                "_end": limit,
                "_sort": "title",
            },
        )
        if not isinstance(songs, list):
            raise NavidromeError("native song list: unexpected answer")
        return [s for s in songs if isinstance(s, dict)]

    async def set_artist_image(self, artist_id: str, image: bytes, content_type: str) -> None:
        """Upload an artist's image, as setting one in Navidrome does (it outranks the
        artist's folder and the external services until removed)."""
        await self.native(
            "POST",
            f"artist/{segment(artist_id)}/image",
            files={"image": ("artist", image, content_type)},
        )

    async def remove_artist_image(self, artist_id: str) -> None:
        await self.native("DELETE", f"artist/{segment(artist_id)}/image")

    async def _pages(self, resource: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        found: dict[str, dict[str, Any]] = {}
        start = 0
        while True:
            page = await self.native_json(
                "GET",
                resource,
                params={**params, "_start": start, "_end": start + 500, "_sort": "id"},
            )
            if not isinstance(page, list):
                raise NavidromeError(f"native {resource} list: unexpected answer")
            for item in page:
                if isinstance(item, dict) and item.get("id"):
                    found.setdefault(str(item["id"]), item)
            if len(page) < 500:
                return list(found.values())
            start += 500

    async def transcodings(self) -> list[dict[str, Any]]:
        """Navidrome's transcoding table (format, command, default bitrate)."""
        return await self._pages("transcoding", {})

    async def players(self) -> list[dict[str, Any]]:
        """Navidrome's players of every user (client, transcoding, bitrate limit)."""
        return await self._pages("player", {})

    async def config(self) -> dict[str, Any] | None:
        """Navidrome's configuration as shown to admins, if this version exposes it."""
        try:
            body = await self.native_json("GET", "config/")
        except NavidromeError:
            return None
        return body if isinstance(body, dict) else None


def _count(value: Any) -> int:
    return value if isinstance(value, int) and value > 0 else 0


def _total(album: dict[str, Any]) -> int | None:
    """The album's track total tag (Navidrome keeps it as an album-level tag)."""
    tags = album.get("tags")
    values = tags.get("tracktotal") if isinstance(tags, dict) else None
    first = values[0] if isinstance(values, list) and values else None
    try:
        total = int(str(first))
    except ValueError:
        return None
    return total if total > 0 else None


def segment(value: str) -> str:
    """One path segment, quoted so that request input cannot address another resource."""
    return quote(value, safe="")

"""Reading Navidrome as a person, with the sign-in their dashboard saved (shared by the
taste profile and the new releases check)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from shijhon.playlists.model import ErrorAnswer, PlaylistError, UpstreamUnavailable

# Asks Navidrome as the account: (method, parameters) -> its "subsonic-response".
Read = Callable[[str, Sequence[tuple[str, str]]], Awaitable[dict[str, Any]]]
# An account's saved sign-in, checked now: its reader.
Account = Callable[[str], Awaitable[Read]]


class NotSignedIn(Exception):
    """The account has no saved sign-in that Navidrome accepts for this library."""


class Unavailable(Exception):
    """Navidrome did not answer for the account; nothing is known about its sign-in."""


class NotFound(Unavailable):
    """Navidrome answered that it has no such item (its error 70): for a list, nothing."""


def account_error(exc: PlaylistError) -> Exception:
    """What Navidrome's failure for a request as the account means: only a refused sign-in
    (or none saved) is ``NotSignedIn``; its "not found" (error 70, an empty library's
    artists too) is ``NotFound``; anything else says nothing about the sign-in."""
    if isinstance(exc, UpstreamUnavailable):
        return Unavailable()
    if isinstance(exc, ErrorAnswer):
        return NotFound() if exc.code == 70 else Unavailable()
    return NotSignedIn()


def people(entry: dict[str, Any]) -> list[tuple[str, str]]:
    """The artists (ID, name) of one of Navidrome's album or song entries: each artist it
    lists, else the one it names."""
    listed = entry.get("artists")
    found = [
        (str(a["id"]), str(a["name"]))
        for a in (listed if isinstance(listed, list) else [])
        if isinstance(a, dict) and a.get("id") and a.get("name")
    ]
    if not found and entry.get("artistId") and entry.get("artist"):
        found = [(str(entry["artistId"]), str(entry["artist"]))]
    return found


def dicts(value: Any) -> list[dict[str, Any]]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []

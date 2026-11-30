"""Catalog data as Shijhon uses it, independent of any catalog's API."""

from __future__ import annotations

import dataclasses
import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

import httpx


class Twins(StrEnum):
    """Which of a clean/explicit pair to show (albums and songs alike)."""

    EXPLICIT = "explicit"
    CLEAN = "clean"
    BOTH = "both"


class ReleaseKind(StrEnum):
    ALBUM = "album"
    SINGLE = "single"
    EP = "ep"
    COMPILATION = "compilation"


# A catalog's key: the catalog part of every reference and ID (``sh.al.<key>.<id>``).
CATALOG_KEY = re.compile(r"[a-z][a-z0-9]*")
# An item's ID, the catalog's own: letters, digits and dots (an ID with other characters
# is one the adapter must translate). The length leaves room for a reference through the
# item (``item_artist``) inside an ID clients are given.
ITEM_ID = re.compile(r"[A-Za-z0-9.]{1,190}")


@dataclass(frozen=True)
class CatalogRef:
    """An item in a catalog, e.g. ``CatalogRef("demo", "900000001")``."""

    catalog: str
    id: str

    def __str__(self) -> str:
        return f"{self.catalog}:{self.id}"

    @classmethod
    def parse(cls, text: str) -> CatalogRef:
        catalog, _, item = text.partition(":")
        if not catalog or not item:
            raise ValueError(f"not a catalog reference: {text!r}")
        return cls(catalog, item)


_ITEM_ARTIST = re.compile(r"([ta])-([A-Za-z0-9.]+)-(\d{1,3})")


def item_artist(item: CatalogRef, kind: str, index: int) -> CatalogRef:
    """The artist credited ``index``-th on a song (``kind`` "t") or an album ("a") whose
    catalog item named no artist item here (search results carry none): resolved from
    that item when used (``catalog.cache``)."""
    return CatalogRef(item.catalog, f"{kind}-{item.id}-{index}")


def parse_item_artist(artist_id: str) -> tuple[str, str, int] | None:
    """(kind, item ID, index) of a reference made by ``item_artist``; None otherwise."""
    match = _ITEM_ARTIST.fullmatch(artist_id)
    return (match.group(1), match.group(2), int(match.group(3))) if match else None


@dataclass(frozen=True)
class CatalogTrack:
    ref: CatalogRef
    title: str
    artist: str  # display credit as the catalog gives it, e.g. "A feat. B"
    duration_ms: int
    disc: int = 1
    number: int = 0
    isrc: str | None = None
    explicit: bool = False
    clean: bool = False  # a clean version of an explicit recording
    album: CatalogRef | None = None
    artists: tuple[str, ...] = ()  # individual artists, when the catalog lists them
    artist_refs: tuple[CatalogRef, ...] = ()  # the artists' catalog items, when known
    album_title: str | None = None
    genres: tuple[str, ...] = ()
    release_date: str | None = None
    # The cover's address with ``{w}`` and ``{h}`` where its size in pixels goes
    # (``artwork_url``); an address without them is used as it is.
    artwork_template: str | None = field(default=None, repr=False)

    @property
    def seconds(self) -> int:
        """Whole seconds for the placeholder's length (at least one)."""
        return max(1, round(self.duration_ms / 1000))


@dataclass(frozen=True)
class CatalogRelease:
    ref: CatalogRef
    title: str
    artist: str  # album artist credit as the catalog gives it
    kind: ReleaseKind
    release_date: str | None  # "YYYY" or "YYYY-MM-DD" as the catalog gives it
    tracks: tuple[CatalogTrack, ...] = ()
    explicit: bool = False
    clean: bool = False  # a clean edition of an explicit release
    genres: tuple[str, ...] = ()
    label: str | None = None
    upc: str | None = None
    track_count: int | None = None
    artists: tuple[str, ...] = ()  # individual album artists, when listed
    artist_refs: tuple[CatalogRef, ...] = ()  # the album artists' catalog items
    artwork_template: str | None = field(default=None, repr=False)
    # A track of it could not be read (skipped): shown, never filled into an owned album.
    incomplete: bool = False
    # Its tracks' disc and track numbers are the catalog's own. False: the catalog sent
    # none, and they are counted in the order it listed the tracks - filled into an owned
    # album only when the owned files are numbered the same way (else: review).
    numbered: bool = True
    # For music under an open license: the license's short name ("CC BY 4.0"), its
    # address, and the release's page at its source - what the release is credited with
    # (``credit``). None: the catalog names none. They say nothing about which recordings
    # the release holds (``CREDIT_FIELDS``: left out where a release is compared).
    license: str | None = None
    license_url: str | None = None
    source_url: str | None = None

    @property
    def year(self) -> int | None:
        return _year(self.release_date)


MAX_LINK = 1000  # characters of an address shown as a link


def link(value: Any) -> str | None:
    """An http(s) address for people to open (a license, a release's page): shown as a
    link, never fetched. None for anything else, one with a user name, one longer than
    ``MAX_LINK``, or with signs that are no part of an address."""
    address = value.strip() if isinstance(value, str) else ""
    if not address or len(address) > MAX_LINK:
        return None
    if any(ch.isspace() or not ch.isprintable() or ch in "\"'<>`{}\\" for ch in address):
        return None
    try:
        parsed = httpx.URL(address)
    except (httpx.InvalidURL, ValueError, TypeError):
        return None
    if parsed.scheme not in ("http", "https") or not parsed.host or parsed.userinfo:
        return None
    return address


# A release's fields that credit it and do not identify its contents.
CREDIT_FIELDS = ("license", "license_url", "source_url")


def credit(release: CatalogRelease) -> str | None:
    """The credit of a release under an open license, in one line: the work, its artist,
    its license and where it is from, as the license asks to be told. None: the catalog
    named no license."""
    if not release.license:
        return None
    by = f" by {release.artist}" if release.artist else ""
    line = f'"{release.title}"{by}, {release.license}'
    if release.license_url:
        line += f" ({release.license_url})"
    if release.source_url:
        line += f". Source: {release.source_url}"
    return line


def license_tags(track: CatalogTrack, release: CatalogRelease) -> dict[str, list[str]]:
    """The tags that credit a recording of a release with a declared open license, as
    Vorbis comments: ``copyright`` in the form Creative Commons recommends for embedded
    metadata ("<year> <artist>. Licensed to the public under <license> verify at <the
    release's page>"), ``license`` (the license's address, else its name: the field
    Xiph's comment guidelines name for it, and the one MusicBrainz Picard and Navidrome
    read), and ``comment`` (the track's credit in one line, which apps show). Empty for a
    release without a license. The track's own artist and title, so that each song of a
    compilation carries its own creator."""
    if not release.license:
        return {}
    named = release.license_url or release.license
    year = f"{release.year} " if release.year else ""
    by = track.artist or release.artist
    copyright = f"{year}{by}. Licensed to the public under {named}".strip()
    if release.source_url:
        copyright += f" verify at {release.source_url}"
    line = f'"{track.title}"' + (f" by {by}" if by else "") + f", {release.license}"
    if release.license_url:
        line += f" ({release.license_url})"
    if release.source_url:
        line += f". Source: {release.source_url}"
    return {"copyright": [copyright], "license": [named], "comment": [line]}


@dataclass(frozen=True)
class CatalogArtist:
    ref: CatalogRef
    name: str
    artwork_template: str | None = field(default=None, repr=False)


def _encode(value: Any) -> Any:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: _encode(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, tuple | list):
        return [_encode(v) for v in value]
    return value


def release_data(release: CatalogRelease) -> dict[str, Any]:
    """A release as plain JSON-ready data (``release_from_data`` reads it back)."""
    data: dict[str, Any] = _encode(release)
    return data


def track_data(track: CatalogTrack) -> dict[str, Any]:
    """A track as plain JSON-ready data (``track_from_data`` reads it back)."""
    data: dict[str, Any] = _encode(track)
    return data


def artist_data(artist: CatalogArtist) -> dict[str, Any]:
    """An artist as plain JSON-ready data (``artist_from_data`` reads it back)."""
    data: dict[str, Any] = _encode(artist)
    return data


def _ref(value: Any) -> CatalogRef:
    return CatalogRef(str(value["catalog"]), str(value["id"]))


def _refs(values: Any) -> tuple[CatalogRef, ...]:
    return tuple(_ref(v) for v in values or ())


def track_from_data(value: dict[str, Any]) -> CatalogTrack:
    known = {f.name for f in dataclasses.fields(CatalogTrack)}
    fields = {k: v for k, v in value.items() if k in known}
    fields["ref"] = _ref(value["ref"])
    fields["album"] = _ref(value["album"]) if value.get("album") else None
    fields["artist_refs"] = _refs(value.get("artist_refs"))
    fields["artists"] = tuple(value.get("artists") or ())
    fields["genres"] = tuple(value.get("genres") or ())
    return CatalogTrack(**fields)


def release_from_data(data: dict[str, Any]) -> CatalogRelease:
    known = {f.name for f in dataclasses.fields(CatalogRelease)}
    fields = {k: v for k, v in data.items() if k in known}
    fields["ref"] = _ref(data["ref"])
    fields["kind"] = ReleaseKind(data["kind"])
    fields["tracks"] = tuple(track_from_data(t) for t in data.get("tracks") or ())
    fields["artist_refs"] = _refs(data.get("artist_refs"))
    fields["artists"] = tuple(data.get("artists") or ())
    fields["genres"] = tuple(data.get("genres") or ())
    return CatalogRelease(**fields)


def artist_from_data(data: dict[str, Any]) -> CatalogArtist:
    return CatalogArtist(_ref(data["ref"]), str(data["name"]), data.get("artwork_template"))


def _year(date: str | None) -> int | None:
    try:
        return int(date[:4]) if date else None
    except ValueError:
        return None


def artwork_url(template: str | None, size: int) -> str | None:
    """A catalog artwork template (``{w}``/``{h}`` placeholders) at ``size`` pixels: the
    address ``Catalog.artwork`` is asked for, and the one clients are given for an
    artist's image. Anything else a catalog's addresses need is its adapter's to fill in
    before it hands the template out."""
    if not template:
        return None
    return template.replace("{w}", str(size)).replace("{h}", str(size))

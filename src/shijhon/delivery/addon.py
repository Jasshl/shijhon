"""Client for add-ons speaking the add-on HTTP protocol (docs/development.md, "The add-on
protocol").

Used endpoints: ``/manifest.json``, ``/resolve-isrc``, ``/resolve`` (when declared) and
``/stream/{id}``; ``/search?q=`` to find a recording at an add-on that declares ``search``
but no ``resolve`` (``Addon.find``) - and, for an add-on whose catalog is in use
(``catalog.addon``), its catalog requests: ``/search?q=``, ``/album/{id}`` and
``/artist/{id}`` (declared as the resources ``search`` and ``catalog``). Shijhon also
understands one optional extension,
declared as the resource
``availability``: ``GET /availability?isrc=&title=&artist=&durationMs=`` answers
``{"available": true|false|null, "id": "<track id>", "preparing": bool}`` — can the add-on
deliver this recording now, without preparing it first? With ``prepare=true`` an add-on
that cannot may start preparing it for next time. The check must not change anything
unless asked to prepare, and must answer quickly.

Settings declared in the manifest are sent as query parameters on every request (manifest
defaults, overridden by the user's values).

Parsing is lenient, because real add-ons differ: numeric IDs are accepted, ``null`` or
empty optional fields are treated as absent, and the stream object may be wrapped. Every
error carries a short reason (never a URL or secret).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import time
from collections.abc import Callable, Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

import anyio
import httpx

from shijhon.delivery import pacing
from shijhon.delivery.netpolicy import denied
from shijhon.delivery.pacing import AddonPace, Paces
from shijhon.matching.normalize import (
    close_duration,
    fold,
    same_artist,
    same_title,
    version_marker,
)

log = logging.getLogger(__name__)

BULK_API_GUARD: ContextVar[Callable[[], None] | None] = ContextVar("bulk_api_guard", default=None)

MAX_JSON_BYTES = 1024 * 1024
TRANSPORTS = {"none": "direct", "hls": "hls", "dash": "dash"}
# What an add-on with a catalog declares: its search, and its albums and artists.
CATALOG = ("search", "catalog")
MAX_ITEM_ID = 190  # ``catalog.model.ITEM_ID``: the longest ID an item can have
SEARCHED = 100  # a search's tracks compared at most, in its order, when finding a recording
# The add-ons (by their configured addresses) that answered a search naming ``kinds`` with
# HTTP 400: searched without it from then on, until Shijhon restarts.
_NO_KINDS: set[str] = set()
# The longest title or artist of a resolved or searched track (as the catalog of an add-on
# reads them): a longer one is no track's, and never goes through the patterns.
MAX_WORDS = 500
SERVICE_TAG = 8  # characters of an item ID that say which service it is of
PREPARING = "not ready yet (HTTP 503 with Retry-After)"
_PLAIN = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
_HEX = frozenset("0123456789ABCDEF")
# An album title's mark of an edited (clean) version, besides the markers of track titles:
# "(Edited)", "[Edited Version]", "- Edited".
_EDITED = re.compile(
    r"[\(\[]\s*edited(?:\s+version)?\s*[\)\]]|\s+-\s+edited(?:\s+version)?\s*(?=$|[\(\[])",
    re.IGNORECASE,
)
_EXPLICIT_WORDS = {"true": True, "explicit": True, "1": True, "yes": True,
                   "false": False, "clean": False, "0": False, "no": False,
                   "notexplicit": False, "not explicit": False}  # fmt: skip


class AddonError(Exception):
    """kind: unavailable | rate_limited | expired | timeout | invalid (an answer about the
    item that Shijhon cannot use: an unexpected status, no URL) | broken (a malformed answer:
    not JSON, too large, unreadable) | denied | failed (an HTTP 5xx, no connection) |
    preparing (an HTTP 503 with a valid ``Retry-After``: not ready yet, ask again then - no
    error) | sign_in (its operator must sign in again: ``needs_sign_in``, with the page where
    they do as ``url`` when it named one - no error) | cooling (not asked: the add-on said
    "too many requests" and its time has not passed). ``retry_after``: the seconds a rate
    limit's or a preparation's ``Retry-After`` named (None: none, or not valid). ``shared``:
    another request's answer, waited for (a manifest read once for several first uses): its
    failure is counted where it was asked. ``code``: the ``error`` a "not ready yet" answer's
    JSON body named (``worker_busy``, ``preparing``; None: none) - never shown, only read."""

    def __init__(
        self,
        kind: str,
        reason: str,
        retry_after: float | None = None,
        *,
        shared: bool = False,
        url: str | None = None,
        code: str | None = None,
    ) -> None:
        super().__init__(f"{kind}: {reason}")
        self.kind = kind
        self.reason = reason
        self.retry_after = retry_after
        self.shared = shared
        self.url = url
        self.code = code


SIGN_IN = "needs_sign_in"  # an add-on's answer: its operator must sign in again
NEEDS_SIGN_IN = "needs sign-in"
SIGN_IN_BYTES = 16 * 1024  # such an answer is small: a longer body is not read as one
# An add-on that said so is passed over this long at a time by plays and downloads (asked
# again after it), until it delivers again.
SIGN_IN_SECONDS = 600


@dataclass(frozen=True)
class SignIn:
    """An add-on's answer that its operator must sign in (or verify) before it can answer
    again; ``url``: the add-on's own page where they do, when it named one (http or https)."""

    url: str | None = None


async def sign_in_needed(response: httpx.Response) -> SignIn | None:
    """Whether ``response`` says the add-on needs its operator to sign in: HTTP 503 with a
    JSON object whose ``error`` is ``needs_sign_in`` (``Retry-After`` or not), optionally
    with a ``url``. Reads its body (a small one only). None: another answer."""
    return _sign_in(await unavailable_body(response))


async def unavailable_body(response: httpx.Response) -> dict[str, Any] | None:
    """The JSON object of an HTTP 503 (a small one only: ``SIGN_IN_BYTES``), read once.
    None: another status, or no such object."""
    if response.status_code != 503:
        return None
    body = b""
    try:
        async for chunk in response.aiter_bytes():
            body += chunk
            if len(body) > SIGN_IN_BYTES:
                return None
    except httpx.HTTPError:
        return None
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _sign_in(data: dict[str, Any] | None) -> SignIn | None:
    if data is None or data.get("error") != SIGN_IN:
        return None
    return SignIn(_page(data.get("url")))


def _page(url: object) -> str | None:
    """An add-on's page to show its operator: an http or https address, without any user
    name or password in it; None for anything else (or one that can't be read)."""
    if not isinstance(url, str) or len(url) > 2048:
        return None
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:  # (an address that can't be read: no page)
        return None
    if parts.scheme not in ("http", "https") or not host:
        return None
    if ":" in host:  # (an IPv6 address, written in brackets)
        host = f"[{host}]"
    netloc = host if port is None else f"{host}:{port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def text(value: Any) -> str | None:
    """Lenient optional string: numbers become strings, blanks become None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):  # (whatever its size: never through a float)
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return str(int(value)) if value.is_integer() else str(value)
    if isinstance(value, str):
        return value.strip() or None
    return None


def number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):  # (an integer too large for a number)
        return None
    return result if math.isfinite(result) else None


def addon_key(name: str, attempt: int = 1) -> str:
    """The key an add-on is given when it is added under the name ``name``: what tells its
    catalog's items from every other add-on's and catalog's (``sh.al.<key>.<id>``), what
    its catalog is known by in references, and what the routing asks it for its own songs
    by. Stored with the add-on (``sources.key``) and never changed: a rename changes only
    the name people see. Made from the name - its letters and digits, and a digest of the
    name as it is written (96 bits: two names do not share one) -, so an add-on removed and
    added again under its name gets its catalog's items back. ``attempt``: the next try when
    the key is taken (another add-on was added under this name and renamed since).

    Also how the keys of add-ons stored before keys were (schema 32) are made: what this
    returns for a name and the first attempt must never change."""
    slug = "".join(ch for ch in fold(name) if ch in _PLAIN)[:16]
    written = name if attempt == 1 else f"{name}\0{attempt}"
    digest = hashlib.sha256(written.encode("utf-8", "surrogatepass")).hexdigest()[:24]
    return f"addon{slug}{digest}"


def item_id(own: Any) -> str | None:
    """An add-on's own ID as a catalog item's ID (letters, digits and dots): letters and
    digits as they are, every other byte as a dot and two hexadecimal digits ("a:b" is
    "a.3Ab"), so the add-on's ID can be read back (``own_id``) - exactly as it was sent: text
    is not trimmed (" a" is another ID than "a"). None: no ID, one too long to carry, one
    that is no text (a lone surrogate), or one that is no path segment ("." and "..": asked
    for, it would be another address of the add-on)."""
    value = own if isinstance(own, str) else text(own)
    if not value or value in (".", "..") or len(value) > MAX_ITEM_ID:
        return None
    try:
        out = "".join(
            ch if ch in _PLAIN else "".join(f".{byte:02X}" for byte in ch.encode()) for ch in value
        )
    except UnicodeEncodeError:
        return None
    return out if len(out) <= MAX_ITEM_ID else None


def own_id(item: str) -> str | None:
    """The add-on's own ID behind a catalog item's (``item_id``); None for anything that
    is not one - also another spelling of one ("a.41" for "aA"): an item has one ID."""
    out = bytearray()
    index = 0
    while index < len(item):
        ch = item[index]
        if ch in _PLAIN:
            out += ch.encode()
            index += 1
        elif ch == "." and len(pair := item[index + 1 : index + 3]) == 2 and set(pair) <= _HEX:
            out.append(int(pair, 16))
            index += 3
        else:
            return None
    try:
        own = out.decode()
    except UnicodeDecodeError:
        return None
    return own if own and item_id(own) == item else None


def service_tag(service: str) -> str:
    """The first characters of every item ID of an add-on's catalog: a digest of
    the service the add-on is - its manifest's ``id``. The catalog's key is the add-on's
    (``addon_key``); the tag ties an item to what answered under that key, so an add-on
    pointed at another service does not get the IDs of the one before (they are not found,
    and its audio is looked up)."""
    return hashlib.sha256(service.encode("utf-8", "surrogatepass")).hexdigest()[:SERVICE_TAG]


def tagged(service: str, own: Any) -> str | None:
    """The item ID for the add-on's own ID ``own``, of the service ``service`` (its
    manifest's ``id``): the service's tag, then the ID (``item_id``). None: no ID Shijhon
    can carry."""
    ident = item_id(own)
    if ident is None or SERVICE_TAG + len(ident) > MAX_ITEM_ID:
        return None
    return service_tag(service) + ident


def untagged(service: str, item: str) -> str | None:
    """The add-on's own ID behind an item ID of the service ``service`` (``tagged``); None
    for an item of another service, or anything else."""
    if item[:SERVICE_TAG] != service_tag(service):
        return None
    return own_id(item[SERVICE_TAG:])


def of_catalog(key: str, ref: str | None) -> bool:
    """Whether ``ref`` (a catalog track, "<key>:<id>") is an item of the catalog of the
    add-on whose key is ``key`` (``addon_key``)."""
    return bool(key) and (ref or "").partition(":")[0] == key


def own_track(key: str, service: str, ref: str | None) -> str | None:
    """The track ID the add-on whose key is ``key`` itself has for a song: when the song
    came from that add-on's catalog (``ref``: its catalog track, "<key>:<id>") while it
    was the service it is now (``service``: its manifest's ``id``), its ID there is the
    add-on's own, and the add-on can be asked for its audio without a lookup. None: a song
    of another catalog, of another service under this key, or of none."""
    found, _, item = (ref or "").partition(":")
    # (A manifest without an ID says nothing about which service it is: looked up.)
    return untagged(service, item) if service and key and found == key else None


def allows_downloads(value: Any) -> bool:
    """A manifest's ``allowDownloads``: False when it is 0, false or "0" (or "false") - the
    add-on asks not to be used for bulk downloads; True when it is absent, 1 or anything
    else."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "false")
    return True


@dataclass(frozen=True)
class FullCatalog:
    """The optional catalog declaration; identity text is validated before it is shown."""

    key: str = ""
    region: str = ""
    client_artwork: bool = False

    @property
    def identity(self) -> str:
        return f"{self.key}.{self.region}" if self.key and self.region else self.key

    @classmethod
    def parse(cls, value: Any) -> FullCatalog:
        value = value if isinstance(value, Mapping) else {}
        key, region = value.get("key", ""), value.get("region", "")
        if not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9]{0,31}", key):
            key = ""
        if key.startswith("addon") or key in ("demo", "none"):
            key = ""
        if not isinstance(region, str) or not re.fullmatch(r"[a-z0-9]{0,16}", region):
            key, region = "", ""
        return cls(key, region, value.get("clientArtwork") is True)


@dataclass(frozen=True)
class Manifest:
    id: str
    name: str
    resources: frozenset[str]
    defaults: dict[str, str] = field(default_factory=dict)
    # False: it asks not to be used for downloads (``allowDownloads``): Shijhon's
    # download-first work and its requests to prepare a song go to other add-ons.
    downloads: bool = True
    full_catalog: FullCatalog | None = None

    @property
    def streams(self) -> bool:
        """Whether the add-on delivers audio: its manifest declares ``stream``. One that does
        not is a catalog only - never asked for audio (``Source.streams``), and listed apart
        on the dashboard."""
        return "stream" in self.resources

    @property
    def catalog(self) -> bool:
        """Whether the add-on can be the catalog: it declares a search, albums and artists
        (``search`` and ``catalog``) and names its ID, which keeps its items apart from
        another service's (``catalog.addon`` refuses one without)."""
        return bool(self.id) and all(resource in self.resources for resource in CATALOG)

    @classmethod
    def parse(cls, data: Mapping[str, Any]) -> Manifest:
        resources: set[str] = set()
        raw_resources = data.get("resources")
        for item in raw_resources if isinstance(raw_resources, list) else []:
            name = text(item.get("name")) if isinstance(item, dict) else text(item)
            if name:
                resources.add(name.lower())
        defaults: dict[str, str] = {}
        raw_settings = data.get("settings")
        for setting in raw_settings if isinstance(raw_settings, list) else []:
            if not isinstance(setting, dict):
                continue
            key = text(setting.get("key"))
            default = setting.get("default")
            if not key or key in ("q", "isrc") or default is None:
                continue
            defaults[key] = _setting_value(default)
        return cls(
            id=text(data.get("id")) or "",
            name=text(data.get("name")) or "",
            resources=frozenset(resources),
            defaults=defaults,
            downloads=allows_downloads(data.get("allowDownloads")),
            full_catalog=FullCatalog.parse(data.get("fullCatalog"))
            if "fullcatalog" in resources
            else None,
        )


def addon_base(url: str) -> httpx.URL:
    """An add-on's base URL from its base or manifest URL: a ``/manifest.json`` ending the
    path is dropped; the query (part of the add-on's link, sent with every request) is
    kept."""
    base = httpx.URL(url.strip())
    path, mark, query = base.raw_path.partition(b"?")
    if path.endswith(b"/manifest.json"):
        path = path[: -len(b"/manifest.json")]
    return base.copy_with(raw_path=(path or b"/") + mark + query)


def sendable(value: Any) -> bool:
    """Whether a stored setting is one an add-on can be sent: text, a number, on or off (or
    nothing). A list or a table - the configuration file allows them - is not: it has no
    form as a query parameter, and went out as an empty value."""
    return value is None or isinstance(value, (str, int, float, bool))


def _setting_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return text(value) or ""


@dataclass(frozen=True)
class StreamInfo:
    url: str = field(repr=False)
    transport: str  # direct | hls | dash
    format: str | None = None
    container: str | None = None
    codec: str | None = None
    quality: str | None = None
    expires_at: float | None = None
    headers: dict[str, str] = field(default_factory=dict, repr=False)

    @property
    def joined(self) -> bool:
        """A DASH manifest or an HLS playlist: its segments are joined into one file
        (``delivery/dash.py``), not one file asked for by range."""
        return self.transport in ("dash", "hls")

    @classmethod
    def parse(cls, data: Mapping[str, Any]) -> StreamInfo:
        if "url" not in data:
            wrapped = data.get("stream")
            streams = data.get("streams")
            if isinstance(wrapped, dict):
                data = wrapped
            elif isinstance(streams, list) and streams and isinstance(streams[0], dict):
                data = streams[0]
        url = text(data.get("url"))
        if not url or not url.lower().startswith(("http://", "https://")):
            raise AddonError("invalid", "stream response without an http(s) URL")
        try:
            parsed = httpx.URL(url)
        except (httpx.InvalidURL, ValueError, TypeError):
            raise AddonError("invalid", "stream response with a malformed URL") from None
        if not parsed.host:
            raise AddonError("invalid", "stream response with a malformed URL")
        manifest = (text(data.get("manifest")) or "").lower()
        transport = TRANSPORTS.get(manifest)
        if transport is None:
            path = parsed.path.lower()
            transport = (
                "hls" if path.endswith(".m3u8") else "dash" if path.endswith(".mpd") else "direct"
            )
        headers = {}
        raw_headers = data.get("headers")
        if isinstance(raw_headers, dict):
            for key, value in raw_headers.items():
                name, val = text(key), text(value)
                if name and val and name.lower() not in _FORBIDDEN_HEADERS:
                    headers[name] = val
        expires = number(data.get("expiresAt"))
        if expires is not None and expires > 1e11:  # milliseconds
            expires /= 1000
        return cls(
            url=url,
            transport=transport,
            format=(text(data.get("format")) or "").lower() or None,
            container=(text(data.get("container")) or "").lower() or None,
            codec=(text(data.get("codec")) or "").lower() or None,
            quality=text(data.get("quality")),
            expires_at=expires,
            headers=headers,
        )


_FORBIDDEN_HEADERS = {"host", "connection", "content-length", "transfer-encoding", "range"}


@dataclass(frozen=True)
class Availability:
    available: bool | None  # None: the add-on cannot tell
    track_id: str | None = None  # the add-on's ID for the recording, if it found one
    preparing: bool = False


@dataclass(frozen=True)
class CachedAvailability:
    """A ready-only cached variant, selected independently of preferred quality."""

    available: bool | None
    selector: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Wanted:
    """The recording a placeholder stands for. ``version``: "clean" or "explicit" when the
    catalog says which version it is."""

    isrc: str | None
    title: str
    artist: str
    duration_ms: int
    version: str | None = None


@dataclass(frozen=True)
class Found:
    """A track an add-on named for a recording: the item of its ``/resolve``, or one of
    the tracks of its search. ``duration_ms``: None (or 0) when it sent no length."""

    id: str | None
    title: str | None
    artist: str | None
    duration_ms: float | None
    isrc: str | None
    # What a search's track says of its version besides its title (``best_match``): its
    # explicit flag (None: none sent), and its album's title.
    explicit: bool | None = None
    album: str | None = None

    @classmethod
    def resolved(cls, item: Mapping[str, Any]) -> Found:
        """A ``/resolve`` item: ``id``, ``title``, ``artist``, ``durationMs`` (or
        ``duration`` in seconds), ``isrc``. Title and artist are bounded as in a search."""
        return cls(
            text(item.get("id")),
            _bounded(text(item.get("title"))),
            _bounded(text(item.get("artist"))),
            _length(item),
            text(item.get("isrc")),
        )

    @classmethod
    def searched(cls, item: Mapping[str, Any]) -> Found:
        """A track of a search's answer, read as the catalog of an add-on reads one:
        ``title`` or ``name``; ``artist`` a name (or an object with one, or a list). A
        title or an artist longer than ``MAX_WORDS`` is none (the track is no match). Also
        its explicit flag (``explicit`` or ``isExplicit``: on or off, or words such as
        "true", "explicit", "false", "clean") and its ``album`` (a title, or an object
        with one)."""
        title = _bounded(text(item.get("title")) or text(item.get("name")))
        album = item.get("album")
        if isinstance(album, Mapping):
            album = text(album.get("title")) or text(album.get("name"))
        return cls(
            text(item.get("id")), title, _bounded(_credit(item.get("artist"))), _length(item),
            text(item.get("isrc")), _explicit(item), _bounded(text(album)),
        )  # fmt: skip


def mismatches(found: Found, wanted: Wanted) -> list[str]:
    """What tells ``found`` from the wanted recording - its "title", "artist", "length", or
    "ISRC (no length sent)" -; none: it is that recording. Title, artist and length (within
    3 s) must match, and the version: a title's version marker on one side only (live,
    remixed, ...) is other audio, and so is a clean edit - a clean track, by its title's
    "(Clean)" or the catalog's flag, needs a track marked "(Clean)", and a track marked so
    needs a clean track -, unless ``found`` carries the wanted ISRC, which settles clean or
    explicit (not the title's other markers). A track without a length will do only with
    the wanted ISRC (some add-ons send no length)."""
    want = _isrc(wanted.isrc)  # a junk ISRC ("-") matches nothing, not a missing one
    recording = len(want) == 12 and _isrc(found.isrc) == want
    duration = found.duration_ms
    # Without a length to compare, only the wanted recording itself will do.
    length = close_duration(int(duration), wanted.duration_ms) if duration else recording
    version = recording or _same_version(found.title, wanted)
    return [
        what
        for what, same in (
            ("title", same_title(found.title, wanted.title) and version),
            ("artist", same_artist(found.artist, wanted.artist)),
            ("length" if duration else "ISRC (no length sent)", length),
        )
        if not same
    ]


def best_match(tracks: list[Found], wanted: Wanted) -> tuple[Found | None, list[str]]:
    """The track of ``tracks`` that is the wanted recording (``mismatches``), and - when
    none is - what tells the closest of them from it (the fewest differences, the first of
    those). Of several that are, the best: the one with the wanted ISRC; then by the
    version - the explicit one, unless the wanted track is clean (by its title or the
    catalog's flag), then the clean one: by the track's explicit flag, then by its
    album's title ("(Clean)", "(Edited)", "(Explicit)"), each the same version first,
    unmarked next, the other version last; then one that carries no other ISRC, one whose
    title marks the version, one with a length, the closest length, the first."""
    want = _isrc(wanted.isrc)
    side = "clean" if (version_marker(wanted.title) or wanted.version) == "clean" else "explicit"

    def against(said: str | None) -> int:
        """0: the wanted version; 1: not said; 2: the other one."""
        return 1 if said is None else 0 if said == side else 2

    best: tuple[tuple[bool, int, int, bool, int, bool, float, int], Found] | None = None
    closest: list[str] = []
    for index, found in enumerate(tracks):
        differs = mismatches(found, wanted)
        if differs:
            if not closest or len(differs) < len(closest):
                closest = differs
            continue
        duration = found.duration_ms
        isrc = _isrc(found.isrc)
        flag = found.explicit
        rank = (
            not (len(want) == 12 and isrc == want),
            against(None if flag is None else "explicit" if flag else "clean"),
            against(album_version(found.album)),
            len(want) == 12 and len(isrc) == 12 and isrc != want,  # another recording's?
            against(version_marker(found.title)),
            not duration,
            abs(duration - wanted.duration_ms) if duration else 0.0,
            index,
        )
        if best is None or rank < best[0]:
            best = (rank, found)
    return (best[1], []) if best is not None else (None, closest)


def album_version(album: str | None) -> str | None:
    """ "clean" or "explicit" as an album's title marks it: the markers of track titles
    ("(Clean)", "[Explicit Version]", "- Clean Edit"), and "(Edited)" as clean."""
    return version_marker(album) or ("clean" if _EDITED.search(album or "") else None)


def _explicit(item: Mapping[str, Any]) -> bool | None:
    """A track's explicit flag - ``explicit``, else ``isExplicit`` -: on or off, 1 or 0,
    or a word ("true", "explicit", "false", "clean"); None when it sends none."""
    for key in ("explicit", "isExplicit"):
        value = item.get(key)
        if isinstance(value, bool):
            return value
        if isinstance(value, int) and value in (0, 1):
            return bool(value)
        if (
            isinstance(value, str)
            and (said := _EXPLICIT_WORDS.get(value.strip().lower())) is not None
        ):
            return said
    return None


def _rejected(differs: list[str]) -> str:
    """ "its title differs", "its title and length differ", "its title, artist and length
    differ"."""
    named = " and ".join([", ".join(differs[:-1]), differs[-1]] if len(differs) > 1
                         else differs)  # fmt: skip
    return f"its {named} {'differs' if len(differs) == 1 else 'differ'}"


@dataclass
class _Reading:
    """A manifest's fetch under way: ``done`` once it ended, ``error`` when it failed."""

    done: anyio.Event = field(default_factory=anyio.Event)
    error: AddonError | None = None
    waits: pacing.Waits | None = None  # what its request waits at the add-on's limits
    # Its urgency: that of the most urgent request waiting for it (``pacing.Joint``).
    urgency: pacing.Joint = field(default_factory=pacing.Joint)


class Addon:
    def __init__(
        self,
        base_url: str,
        settings: Mapping[str, Any] | None,
        http: httpx.AsyncClient,
        pace: AddonPace | None = None,
        paces: Paces | None = None,
    ) -> None:
        self.base_url = base_url  # as configured (its limits' entry in ``paces``)
        self.base = addon_base(base_url)
        self._home = pacing.origin(str(self.base))
        # (A list or a table is not sent: the add-on's own default applies.)
        self.settings = {k: _setting_value(v) for k, v in (settings or {}).items() if sendable(v)}
        self.http = http
        # Its limits: every request below takes its turn there first - the wait is part of
        # the caller's own time (its budget's scope cancels it). ``pace``: its address's,
        # until its manifest names the add-on (``paces.identify``: its own from then on). A
        # request redirected to another origin takes its turn at that address's
        # (``paces``).
        self._address = pace
        self._own: AddonPace | None = None
        self.paces = paces
        self._manifest: Manifest | None = None
        self.manifest_read_at = 0.0
        self._refresh_lock = anyio.Lock()
        self._reading: _Reading | None = None  # the manifest's fetch under way

    def _url(self, resource: str, params: Mapping[str, str] | None = None) -> httpx.URL:
        defaults = self._manifest.defaults if self._manifest else {}
        query = self.base.params.merge(defaults).merge(self.settings).merge(params or {})
        if resource == "cached" or resource.startswith("cached-stream/"):
            # These endpoints select an actual cached variant, whatever the preferred
            # quality saved in this add-on's usual settings or URL.
            query = query.remove("quality").remove("atmos")
        path = self.base.raw_path.split(b"?", 1)[0].rstrip(b"/") + b"/" + resource.encode()
        if query:
            path += b"?" + str(query).encode()
        return self.base.copy_with(raw_path=path)

    @property
    def pace(self) -> AddonPace | None:
        """The add-on's limits: its own once its manifest named it, before that its
        address's."""
        return self._own or self._address

    def _named(self, manifest: Manifest, asked: list[AddonPace]) -> Manifest:
        """The manifest just read (``asked``: where its request's hops took their turns):
        its ``id`` names the add-on its limits are of - which count the hops that took
        their turns at its address too."""
        if self.paces is not None:
            own = self._own = self.paces.identify(self.base_url, manifest.id)
            if own is not None and own is not self._address:
                for pace in asked:
                    if pace is self._address:
                        own.charge()
        return manifest

    def _pace_at(self, url: httpx.URL) -> AddonPace | None:
        """The limits a request to ``url`` counts at: the add-on's own at its origin, the
        address's elsewhere (a redirect's hop)."""
        if self.paces is None or pacing.origin(str(url)) == self._home:
            return self.pace
        return self.paces.of(str(url)) or self.pace

    async def _json(
        self,
        resource: str,
        params: Mapping[str, str] | None = None,
        *,
        asked: list[AddonPace] | None = None,
    ) -> Any:
        """``asked``: where each hop of the request took its turn, noted there."""
        asked = [] if asked is None else asked  # the limits each hop took its turn at

        async def turn(url: httpx.URL) -> None:
            guard = BULK_API_GUARD.get()
            if guard is not None:
                guard()
            pace = self._pace_at(url)
            if pace is not None:
                await pace.request()
                if guard is not None:
                    guard()  # a sibling may have answered 429 while this waited
                asked.append(pace)

        def limited(named: float | None = None) -> None:
            """ "Too many requests": the origin that said so is left alone from here on -
            whoever asked (a lookup, a check, a preparation request in the background)."""
            if asked:
                asked[-1].limited(named)

        try:
            async with pacing.get(
                self.http,
                self._url(resource, params),
                turn=turn,
                headers={"accept": "application/json"},
            ) as response:
                if response.status_code == 429:
                    retry = pacing.retry_after(response.headers.get("retry-after"))
                    limited(retry)
                    raise AddonError("rate_limited", "HTTP 429", retry)
                if response.status_code == 404:
                    raise AddonError("unavailable", "not found (HTTP 404)")
                if response.status_code == 410:
                    raise AddonError("expired", "gone (HTTP 410)")
                if response.status_code in (401, 403):
                    raise AddonError("unavailable", f"refused (HTTP {response.status_code})")
                if response.status_code == 503:
                    data = await unavailable_body(response)
                    if (signed_out := _sign_in(data)) is not None:
                        raise AddonError("sign_in", NEEDS_SIGN_IN, url=signed_out.url)
                    ready_in = pacing.retry_after(response.headers.get("retry-after"))
                    if ready_in is not None:  # (whatever its body says; its code kept)
                        code = text(data.get("error")) if data is not None else None
                        raise AddonError("preparing", PREPARING, ready_in, code=code)
                if response.status_code >= 500:
                    raise AddonError("failed", f"add-on error (HTTP {response.status_code})")
                if response.status_code != 200:
                    raise AddonError("invalid", f"unexpected HTTP {response.status_code}")
                body = b""
                async for chunk in response.aiter_bytes():
                    body += chunk
                    if len(body) > MAX_JSON_BYTES:
                        raise AddonError("broken", "response too large")
        except pacing.Blocked:  # left alone after a rate limit: nothing is sent
            raise AddonError("cooling", pacing.BLOCKED) from None
        except httpx.ConnectTimeout as exc:  # no connection: an error, not a slow answer
            raise AddonError("failed", type(exc).__name__) from exc
        except httpx.TimeoutException as exc:
            raise AddonError("timeout", type(exc).__name__) from exc
        except httpx.HTTPError as exc:
            if denied(exc):
                raise AddonError("denied", "destination not allowed by the network policy") from exc
            raise AddonError("failed", type(exc).__name__) from exc
        try:
            data = json.loads(body)
        except (ValueError, RecursionError) as exc:  # (nested too deeply: no JSON of ours)
            raise AddonError("broken", "response is not JSON") from exc
        if isinstance(data, dict):
            error = text(data.get("error")) or ""
            if "ratelimit" in error.replace(" ", "").replace("_", "").lower():
                limited()
                raise AddonError("rate_limited", "add-on reported a rate limit")
        return data

    async def manifest(self) -> Manifest:
        """The add-on's manifest, read once: requests that need it while it is being read
        wait for that one fetch - and get its failure when it fails (``shared``); when
        the request that read it is cut short, one of them reads it."""
        while self._manifest is None:
            reading = self._reading
            if reading is not None:
                await self._read_by(reading)
                continue
            reading = self._reading = _Reading()
            mine = pacing.current() or pacing.Urgency()
            try:
                # (Its own request: not one for a song, whose time a play may lengthen.)
                with (
                    pacing.watched() as reading.waits,
                    pacing.lasting(None),
                    reading.urgency.wanted(mine),
                    pacing.urgent(reading.urgency),
                ):
                    self._manifest = await self._read_manifest()
            except AddonError as exc:
                reading.error = exc
                raise
            except Exception as exc:  # any other failure is shared too (not fetched by each)
                reason = f"unreadable manifest ({type(exc).__name__})"
                reading.error = AddonError("broken", reason)
                raise reading.error from None
            finally:  # (cut short: no error to share - the next one waiting reads it)
                self._reading = None
                reading.done.set()
        return self._manifest

    async def _read_by(self, reading: _Reading) -> None:
        """Wait for another request's read of the manifest. What that request waits at the
        add-on's request limit, this one waits there too (its time running out meanwhile is
        no slow add-on); its failure is this one's (``shared``)."""
        mine = pacing.watching()
        joined = reading.waits.joined() if reading.waits is not None else None
        try:
            # (The read is as urgent as this request meanwhile: a play waiting for a read a
            # radio began has it read as a play's.)
            with reading.urgency.wanted(pacing.current() or pacing.Urgency()):
                await reading.done.wait()
        finally:
            if mine is not None and reading.waits is not None and joined is not None:
                mine.shared(reading.waits, joined)
        if reading.error is not None:
            error = reading.error
            raise AddonError(
                error.kind,
                error.reason,
                error.retry_after,
                shared=True,
                url=error.url,
                code=error.code,
            )

    async def _read_manifest(self) -> Manifest:
        asked: list[AddonPace] = []
        data = await self._json("manifest.json", asked=asked)
        if not isinstance(data, dict):
            raise AddonError("broken", "manifest is not an object")
        try:
            manifest = Manifest.parse(data)
            self.manifest_read_at = time.monotonic()
        except Exception as exc:
            raise AddonError("broken", f"unreadable manifest ({type(exc).__name__})") from None
        return self._named(manifest, asked)

    async def resolve_isrc(self, isrc: str) -> str | None:
        manifest = await self.manifest()
        if "isrc" not in manifest.resources:
            return None
        try:
            data = await self._json("resolve-isrc", {"isrc": isrc.upper()})
        except AddonError as exc:
            if exc.kind == "unavailable" and "404" in exc.reason:
                return None
            raise
        if not isinstance(data, dict):
            return None
        return text(data.get("trackId")) or text(data.get("id"))

    async def resolve_recording(self, wanted: Wanted, notes: list[str] | None = None) -> str | None:
        """``/resolve`` fallback: its item is accepted only when it is the wanted recording
        (``mismatches``: title, artist, length, version; an item without a length only with
        the wanted ISRC). A rejected match is noted in ``notes``, for the log."""
        manifest = await self.manifest()
        if "resolve" not in manifest.resources:
            return None
        params = {
            "title": wanted.title,
            "artist": wanted.artist,
            "durationMs": str(wanted.duration_ms),
        }
        if wanted.isrc:
            params["isrc"] = wanted.isrc
        try:
            data = await self._json("resolve", params)
        except AddonError as exc:
            if exc.kind == "unavailable":
                return None
            raise
        item = data.get("item") if isinstance(data, dict) else None
        if not isinstance(item, dict):
            return None
        found = Found.resolved(item)
        differs = mismatches(found, wanted)
        if differs:
            if notes is not None:
                notes.append(f"a match was rejected: {_rejected(differs)}")
            return None
        return found.id

    async def search_recording(self, wanted: Wanted, notes: list[str] | None = None) -> str | None:
        """The wanted recording found through the add-on's search, ``GET /search?q=<artist>
        <title>``: of the tracks it answers with (its first ``SEARCHED``), the best that is
        the wanted recording by the rules of ``/resolve`` (``best_match``); none when
        none is. When tracks were there but none was it, ``notes`` say why the closest was
        not (for the log). Errors as ``/resolve``'s: "not found" (HTTP 404) and a refusal
        (401, 403) are None - the add-on lacks the recording; the others are raised."""
        manifest = await self.manifest()
        if "search" not in manifest.resources:
            return None
        term = f"{wanted.artist} {wanted.title}".strip()
        try:
            data = await self.search(term, kinds=("track",))
        except AddonError as exc:
            if exc.kind == "unavailable":
                return None
            raise
        listed = data.get("tracks") if isinstance(data, dict) else None
        tracks = [
            found
            for item in (listed[:SEARCHED] if isinstance(listed, list) else [])
            if isinstance(item, dict) and (found := Found.searched(item)).id is not None
        ]
        best, closest = best_match(tracks, wanted)
        if best is not None:
            return best.id
        if closest and notes is not None:
            of = "the search's one track" if len(tracks) == 1 else (
                f"the closest of {len(tracks)} tracks searched")  # fmt: skip
            notes.append(f"a match was rejected: {_rejected(closest)} ({of})")
        return None

    async def find(self, wanted: Wanted, notes: list[str] | None = None) -> str | None:
        """The add-on's track ID for the wanted recording: by its ISRC lookup when it has
        one and the recording an ISRC; then by ``/resolve`` - or, at an add-on without
        ``/resolve``, by its search. None: not found (or no way to look) - and, without
        asking, at an add-on that does not stream (its audio is what the ID is for)."""
        if "stream" not in (await self.manifest()).resources:
            return None
        track_id = await self.resolve_isrc(wanted.isrc) if wanted.isrc else None
        if track_id is None:
            if "resolve" in (await self.manifest()).resources:
                track_id = await self.resolve_recording(wanted, notes)
            else:
                track_id = await self.search_recording(wanted, notes)
        return track_id

    async def availability(self, wanted: Wanted, *, prepare: bool = False) -> Availability | None:
        """The add-on's answer to "can you deliver this now?", or None if it has no such
        check (the ``availability`` extension) - or does not stream at all."""
        manifest = await self.manifest()
        if "availability" not in manifest.resources or "stream" not in manifest.resources:
            return None
        params = {
            "title": wanted.title,
            "artist": wanted.artist,
            "durationMs": str(wanted.duration_ms),
        }
        if wanted.isrc:
            params["isrc"] = wanted.isrc
        if prepare:
            params["prepare"] = "true"
        try:
            data = await self._json("availability", params)
        except AddonError as exc:
            if exc.kind == "unavailable":
                return Availability(False)
            raise
        if not isinstance(data, dict):
            return Availability(None)
        value = data.get("available")
        available = value if isinstance(value, bool) else None
        return Availability(available, text(data.get("id")), data.get("preparing") is True)

    async def cached(self, wanted: Wanted) -> CachedAvailability | None:
        """A pure check for a cached recording; absent capability stays unknown (as for an
        add-on that does not stream)."""
        if not {"cached", "stream"} <= (await self.manifest()).resources:
            return None
        params = {
            "title": wanted.title,
            "artist": wanted.artist,
            "durationMs": str(wanted.duration_ms),
        }
        if wanted.isrc:
            params["isrc"] = wanted.isrc
        if wanted.version:
            params["version"] = wanted.version
        try:
            data = await self._json("cached", params)
        except AddonError as exc:
            if exc.kind in ("unavailable", "expired"):
                return CachedAvailability(False)
            raise
        if not isinstance(data, dict):
            return CachedAvailability(None)
        available = data.get("available")
        selector = text(data.get("selector"))
        if selector is not None and (len(selector) > 512 or selector in (".", "..")):
            selector = None
        if available is True and selector is None:
            return CachedAvailability(None)
        return CachedAvailability(available if isinstance(available, bool) else None, selector)

    async def cached_stream(self, selector: str) -> StreamInfo:
        """Ready-only retrieval: a missing/expired selector never invokes normal resolve."""
        if "cached" not in (await self.manifest()).resources:
            raise AddonError("unavailable", "add-on has no cached retrieval")
        data = await self._json("cached-stream/" + _segment(selector))
        if not isinstance(data, dict):
            raise AddonError("broken", "cached stream response is not an object")
        return StreamInfo.parse(data)

    @property
    def known(self) -> Manifest | None:
        """The manifest as read before (``manifest``); None while it has not been."""
        return self._manifest

    async def reread(self) -> Manifest:
        """The manifest read again now (a check of the add-on): one request, past the one
        read before, which it replaces."""
        self._manifest = await self._read_manifest()
        return self._manifest

    async def refresh_manifest(self, age: float, *, force: bool = False) -> Manifest:
        """Coalesce freshness checks; a failed read preserves the known manifest.

        Failed attempts wait ``age`` too, so an outage adds no per-request probe.
        """
        requested = time.monotonic()
        async with self._refresh_lock:
            if self._manifest is None:
                return await self.manifest()
            if self.manifest_read_at < requested and (
                force or requested - self.manifest_read_at >= age
            ):
                self.manifest_read_at = time.monotonic()
                try:
                    await self.reread()
                finally:
                    self.manifest_read_at = time.monotonic()
            return self._manifest

    async def has_catalog(self) -> bool:
        """Whether the add-on declares a catalog: its search and its albums and
        artists (the resources ``search`` and ``catalog``)."""
        resources = (await self.manifest()).resources
        return all(resource in resources for resource in CATALOG)

    async def search(
        self, term: str, limit: int | None = None, kinds: Iterable[str] | None = None
    ) -> Any:
        """The add-on's answer to ``GET /search?q=`` as it sent it (``catalog.addon`` reads
        it): tracks, albums and artists for ``term`` - ``kinds``: only those (``track``,
        ``album``, ``artist``), when the add-on takes that. One that answers HTTP 400 to
        it is asked again without, and never with it again until Shijhon restarts (an
        add-on that ignores it answers every list, which callers leave unread)."""
        params = {"q": term, **({"limit": str(limit)} if limit else {})}
        if kinds is not None and self.base_url not in _NO_KINDS:
            try:
                return await self._json("search", {**params, "kinds": ",".join(sorted(kinds))})
            except AddonError as exc:
                if exc.kind != "invalid" or "HTTP 400" not in exc.reason:
                    raise
                _NO_KINDS.add(self.base_url)
                log.info("an add-on refused a search for some kinds of items: searched for all")
        return await self._json("search", params)

    async def album(self, album_id: str) -> Any:
        """Its answer to ``GET /album/{id}``: the album with its tracks."""
        return await self._json("album/" + _segment(album_id))

    async def artist(self, artist_id: str) -> Any:
        """Its answer to ``GET /artist/{id}``: the artist with albums and top tracks."""
        return await self._json("artist/" + _segment(artist_id))

    async def catalog_track(self, track_id: str) -> Any:
        return await self._json("catalog/track/" + _segment(track_id))

    async def catalog_similar(self, kind: str, ident: str, limit: int) -> Any:
        resource = {"artist": "similarartists", "track": "similartracks"}[kind]
        if resource not in (await self.manifest()).resources:
            raise AddonError("unavailable", "add-on does not offer these recommendations")
        return await self._json(f"catalog/{kind}/{_segment(ident)}/similar", {"limit": str(limit)})

    async def catalog_isrc(self, isrc: str) -> Any:
        return await self._json("catalog/isrc/" + _segment(isrc))

    async def catalog_releases(self, artist_id: str, cursor: str) -> Any:
        return await self._json(
            "catalog/artist/" + _segment(artist_id) + "/releases", {"cursor": cursor}
        )

    async def stream(self, track_id: str) -> StreamInfo:
        manifest = await self.manifest()
        if "stream" not in manifest.resources:
            raise AddonError("unavailable", "add-on does not stream")
        data = await self._json("stream/" + _segment(track_id))
        if not isinstance(data, dict):
            raise AddonError("broken", "stream response is not an object")
        try:
            return StreamInfo.parse(data)
        except AddonError:
            raise
        except Exception as exc:  # anything else in a hostile or broken answer
            raise AddonError(
                "broken", f"unreadable stream response ({type(exc).__name__})"
            ) from None


def _segment(own: str) -> str:
    """An add-on's ID as one segment of a request's path. "." and ".." are none: sent, they
    would name another address of the add-on."""
    if own in ("", ".", ".."):
        raise AddonError("invalid", "an ID that cannot be asked for")
    return quote(own, safe="")


def _isrc(value: str | None) -> str:
    return "".join(ch for ch in value or "" if ch.isalnum()).upper()


def _length(item: Mapping[str, Any]) -> float | None:
    """A track's length in milliseconds: ``durationMs``, else ``duration`` in seconds."""
    duration = number(item.get("durationMs"))
    if duration is None and (seconds := number(item.get("duration"))) is not None:
        duration = seconds * 1000
    return duration


def _credit(value: Any) -> str | None:
    """A track's artist: a name, an object's ``name`` (or ``title``), or several of
    either."""
    if isinstance(value, list):
        names = (_credit(item) for item in value[:20] if not isinstance(item, list))
        return ", ".join(name for name in names if name) or None
    if isinstance(value, Mapping):
        value = text(value.get("name")) or text(value.get("title"))
    return text(value)


def _bounded(words: str | None) -> str | None:
    return words if words is None or len(words) <= MAX_WORDS else None


def _same_version(title: str | None, wanted: Wanted) -> bool:
    """A clean edit is other audio: a clean track (its title or the catalog's flag)
    and an item marked "(Clean)" go only together. An explicit or plain item is otherwise
    the track's version (plain titles are the usual, explicit, version)."""
    item = version_marker(title)
    want = version_marker(wanted.title) or wanted.version
    return (item == "clean") == (want == "clean")

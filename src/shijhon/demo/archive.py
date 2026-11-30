"""The demo catalog's music: openly licensed netlabel releases at the Internet Archive.

The Internet Archive's ``netlabels`` collection holds releases that netlabels and artists
published under Creative Commons licenses. Its public API needs no account and no key:

- ``GET /advancedsearch.php?q=…&output=json`` searches items (a release is an item);
- ``GET /metadata/{identifier}`` describes one item and lists its files, each audio file
  with its title, artist, track number and length;
- ``GET /download/{identifier}/{file}`` is a file itself (ranges, a strong ETag), and
  ``GET /services/img/{identifier}`` the item's picture.

**Licenses.** A release is used only when its ``licenseurl`` names exactly one Creative
Commons license the demo catalog serves (``license_of``): CC BY, BY-SA, BY-ND and the
NonCommercial ones, BY-NC, BY-NC-SA and BY-NC-ND, in the versions and jurisdiction ports
Creative Commons published, and CC0. The Public Domain Mark (no license: a statement
about a work's status) and everything else are left out. A license at the Archive is
what the item's uploader declared; the Archive does not verify it, and neither does
Shijhon. Its terms allow using such material by that license "to the extent you trust the
declaration and declarer". The NonCommercial licenses allow no commercial use: an
installation that is run commercially should not use the demo catalog. The license is checked
on every item read, not only in the search's filter, and each release carries its
license, its address and its page at the Archive (``license``, ``licenseUrl``,
``sourceUrl``), which Shijhon shows as the release's credit.

**Manners.** The demo catalog's own requests - searches and items' metadata - are few and
paced (``Paced``: two at a time, a quarter second apart), every answer is kept in memory
for a while (searches a quarter hour, items six hours), and the same question asked
several times at once is sent once. "Too many requests" or "busy" from the Archive stops
every request for as long as its ``Retry-After`` says (seconds or a date; never shorter),
also those already waiting for their turn, and is passed on, so Shijhon leaves the demo catalog
alone for that long. Audio and covers are not among these requests: Shijhon fetches them
like any add-on's, under that add-on's own limits. Requests carry Shijhon's own
``User-Agent``.

**Where the audio is asked for.** A track's link is the Archive's own address for the
file, ``/download/{identifier}/{file}``, which redirects to the storage node that holds
it. Shijhon fetches it like any add-on's link, under the same rules: its strong entity
tag, its size and its first bytes tell a play's file, and a later range of another file
is never joined to it. (Asking the node directly starts about twice as fast - measured
0.7 s against 1.2-1.6 s - but a node's file can differ from the one a play began with
when the node changes, and this is a demo: the address that always names the Archive's
current file is used.)

**An item that is gone** - the Archive answers 404 or 410, an empty record, or a record
marked dark - is no release, remembered as gone for a quarter hour.

What is read of an answer is bounded (``MAX_BYTES``, ``MAX_FILES``), and an item that
cannot be read is no release: left out of a list, "not found" when asked for.
"""

from __future__ import annotations

import email.utils
import hashlib
import json
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import quote

import anyio
import httpx

log = logging.getLogger(__name__)

ARCHIVE = "https://archive.org"
COLLECTION = "netlabels"
MAX_BYTES = 4 * 1024 * 1024  # of one answer
MAX_FILES = 5000  # files of an item looked at
MAX_TRACKS = 500
MAX_IDENTIFIER = 100  # the Archive's own limit
SEARCH_ROWS = 50
ARTIST_ROWS = 100
SEARCH_SECONDS = 900.0
ITEM_SECONDS = 6 * 3600.0
MISSING_SECONDS = 900.0
KEPT_SEARCHES = 256
KEPT_ITEMS = 512
BUSY_SECONDS = 30.0  # a "busy" that names no time

_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
# The licenses used, as Creative Commons published them: the unported (international)
# versions, the versions that have jurisdiction ports, and those jurisdictions. A version
# or a port that was never published is no license.
_KINDS = ("by", "by-sa", "by-nd", "by-nc", "by-nc-sa", "by-nc-nd")
_UNPORTED = ("1.0", "2.0", "2.5", "3.0", "4.0")
_PORTED = ("2.0", "2.1", "2.5", "3.0")
_PORTS = frozenset(
    [
        "ar",
        "at",
        "au",
        "be",
        "bg",
        "br",
        "ca",
        "ch",
        "cl",
        "cn",
        "co",
        "cr",
        "cz",
        "de",
        "dk",
        "ec",
        "ee",
        "eg",
        "es",
        "fi",
        "fr",
        "gr",
        "gt",
        "hk",
        "hr",
        "hu",
        "ie",
        "il",
        "in",
        "it",
        "jp",
        "kr",
        "lu",
        "mk",
        "mt",
        "mx",
        "my",
        "nl",
        "no",
        "nz",
        "pe",
        "ph",
        "pl",
        "pr",
        "pt",
        "ro",
        "rs",
        "scotland",
        "se",
        "sg",
        "si",
        "th",
        "tw",
        "ug",
        "uk",
        "us",
        "vn",
        "za",
    ]
)
_LICENSE = re.compile(
    r"https?://(?:www\.)?creativecommons\.org/"
    r"(?:licenses/(by|by-sa|by-nd|by-nc|by-nc-sa|by-nc-nd)/(\d\.\d)(?:/([a-z]{2,8}))?"
    r"|publicdomain/(zero)/(1\.0))"
    # (The same license's own pages: its deed and its legal code, in any language.)
    r"(?:/(?:deed|legalcode)(?:\.[A-Za-z-]{2,8})?)?/?",
)
# The search's own license filter (the Archive's query language): the same licenses.
_LICENSE_QUERY = (
    "licenseurl:(*creativecommons.org\\/licenses\\/by\\/*"
    " OR *creativecommons.org\\/licenses\\/by-sa\\/*"
    " OR *creativecommons.org\\/licenses\\/by-nd\\/*"
    " OR *creativecommons.org\\/licenses\\/by-nc\\/*"
    " OR *creativecommons.org\\/licenses\\/by-nc-sa\\/*"
    " OR *creativecommons.org\\/licenses\\/by-nc-nd\\/*"
    " OR *creativecommons.org\\/publicdomain\\/zero\\/*)"
)
_SCOPE = f"collection:{COLLECTION} AND mediatype:audio AND {_LICENSE_QUERY}"
# An item's audio formats as the Archive names them, the best to play first: lossless
# before lossy, compressed before plain waveforms (which are large), and the Archive's
# low-bitrate copies never. Each with the ending and the type its file is delivered as.
_FORMATS: dict[str, tuple[int, str, str]] = {
    "flac": (0, "flac", "audio/flac"),
    "24bit flac": (1, "flac", "audio/flac"),
    "apple lossless audio": (2, "m4a", "audio/mp4"),
    "vbr mp3": (3, "mp3", "audio/mpeg"),
    "mp3": (3, "mp3", "audio/mpeg"),
    "ogg vorbis": (6, "ogg", "audio/ogg"),
    "opus": (6, "opus", "audio/ogg"),
    "wave": (9, "wav", "audio/wav"),
    "aiff": (10, "aiff", "audio/aiff"),
}
_BITRATE = re.compile(r"(\d{2,4})kbps mp3")
# What names an audio recording among an item's files, playable here or not (the others
# are artwork, texts, the Archive's own records).
_AUDIO = ("mp3", "flac", "ogg", "opus", "wave", "aiff", "lossless", "aac", "m4a", "wma",
          "shorten", "monkey", "audio")  # fmt: skip


def _format(name: Any) -> tuple[int, str, str] | None:
    """How good an Archive format is to play, with its ending and type; None: not played."""
    said = _text(name).lower()
    if said in _FORMATS:
        return _FORMATS[said]
    found = _BITRATE.fullmatch(said)
    if found is None or int(found.group(1)) < 128:
        return None
    rate = int(found.group(1))
    return (4 if rate >= 256 else 5 if rate >= 192 else 7, "mp3", "audio/mpeg")


def _recording(name: Any) -> bool:
    """Whether an uploaded file of this format is a recording (a track), by its name."""
    said = _text(name).lower()
    return any(word in said for word in _AUDIO)


_NUMBER = re.compile(r"\s*(\d{1,4})(?:\s*/\s*\d+)?\s*")
_LEADING_NUMBER = re.compile(r"^\s*\d{1,3}[\s._-]+(?=\S)")
_TAG = re.compile(r"^\s*\[[^\]]{1,40}\]\s*|\s*\[[^\]]{1,40}\]\s*$")
_WORD = re.compile(r"[^\W_]+", re.UNICODE)


class Unavailable(Exception):
    """The Archive did not answer usably. ``retry_after``: it said it is busy, for this
    long (seconds)."""

    def __init__(self, reason: str, retry_after: float | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retry_after = retry_after


@dataclass(frozen=True)
class Service:
    """Where the music is (tests: a stand-in)."""

    api: str = ARCHIVE


MAX_RETRY_AFTER = 3600.0


def retry_after(header: str | None, *, now: float | None = None) -> float | None:
    """The seconds an HTTP ``Retry-After`` asks for: a number of seconds or an HTTP date
    (the seconds until then; one that has passed: 0), at most ``MAX_RETRY_AFTER``. None
    for no header, or one that is neither."""
    text = (header or "").strip()
    if not text:
        return None
    if re.fullmatch(r"\d+(\.\d+)?", text):
        return min(float(text), MAX_RETRY_AFTER)
    try:
        when = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None:
        return None
    current = time.time() if now is None else now
    return min(max(0.0, when.timestamp() - current), MAX_RETRY_AFTER)


@dataclass(frozen=True)
class License:
    name: str  # "CC BY 3.0"
    url: str


def license_of(value: Any) -> License | None:
    """The license a ``licenseurl`` names, when it is one of those the demo catalog serves:
    CC BY, BY-SA, BY-ND, BY-NC, BY-NC-SA and BY-NC-ND in a version and a jurisdiction's
    port that Creative Commons published, and CC0. None for every other: a version or
    port that does not exist, the Public Domain Mark (a statement about a work's status,
    which grants nothing and may not hold everywhere), several declarations at once, and
    anything that is not exactly a license's own address."""
    if isinstance(value, list):
        value = value[0] if len(value) == 1 else None  # (two declarations: which one?)
    found = _LICENSE.fullmatch(value.strip()) if isinstance(value, str) else None
    if found is None:
        return None
    kind, version, port, public, public_version = found.groups()
    if public:
        return License(
            "CC0 1.0", f"https://creativecommons.org/publicdomain/zero/{public_version}/"
        )
    if port:
        if version not in _PORTED or port not in _PORTS:
            return None
        if version == "2.1" and port not in ("au", "ca", "es", "jp"):
            return None
    elif version not in _UNPORTED:
        return None
    name = f"CC {kind.upper()} {version}" + (f" {port.upper()}" if port else "")
    path = f"{kind}/{version}/" + (f"{port}/" if port else "")
    return License(name, f"https://creativecommons.org/licenses/{path}")


@dataclass(frozen=True)
class Track:
    """One recording of an item. Its ID is of the recording, the file the label uploaded
    (``track_id``), whichever of its copies is played: ``file`` is the best of them now."""

    id: str
    title: str
    artist: str
    seconds: float
    number: int | None
    file: str = field(repr=False)
    format: str = ""  # "flac", "mp3", "ogg"
    content_type: str = ""
    genre: str = ""
    disc: int = 1


@dataclass(frozen=True)
class Release:
    id: str  # the Archive's identifier
    title: str
    artists: tuple[str, ...]
    date: str  # "YYYY", "YYYY-MM-DD" or ""
    license: License
    tracks: tuple[Track, ...] = ()  # of an item read; a search's result has none
    genres: tuple[str, ...] = ()
    label: str = ""
    # Not all its recordings are among ``tracks``: more than are read, one without a
    # length, one in no format that plays. Shown, never used to complete an owned album.
    incomplete: bool = False

    @property
    def artist(self) -> str:
        return ", ".join(self.artists)

    @property
    def page(self) -> str:
        return f"{ARCHIVE}/details/{self.id}"


def stem_of(file: str) -> str:
    """A recording's name: its uploaded file's, without the ending."""
    return file.rsplit(".", 1)[0] if "." in file.rsplit("/", 1)[-1] else file


def track_id(identifier: str, file: str) -> str:
    """The ID of the recording uploaded as ``file`` (or derived from it): the item, and
    a digest of the recording's name. It stays the same whichever format is played, and
    when the Archive derives another copy later."""
    return f"{identifier}~{hashlib.sha256(stem_of(file).encode()).hexdigest()[:12]}"


def _text(value: Any) -> str:
    if isinstance(value, list):
        value = next((v for v in value if isinstance(v, str) and v.strip()), "")
    return " ".join(value.split())[:500] if isinstance(value, str) else ""


def _names(value: Any) -> tuple[str, ...]:
    values = value if isinstance(value, list) else [value]
    names = [" ".join(v.split())[:200] for v in values[:20] if isinstance(v, str) and v.strip()]
    return tuple(dict.fromkeys(names))


def _seconds(value: Any) -> float | None:
    """A file's length: seconds ("207.87") or a clock time ("06:13", "1:24:00")."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parts = [float(part) for part in value.strip().split(":")]
    except ValueError:
        return None
    if len(parts) > 3 or any(part < 0 for part in parts):
        return None
    seconds = 0.0
    for part in parts:
        seconds = seconds * 60 + part
    return seconds if 0 < seconds <= 24 * 3600 else None


def _date(metadata: Mapping[str, Any]) -> str:
    date = _text(metadata.get("date"))[:10]
    if re.fullmatch(r"\d{4}(-\d{2}(-\d{2})?)?", date) and not date.startswith("0000"):
        return date
    year = _text(metadata.get("year"))
    return year if re.fullmatch(r"[12]\d{3}", year) else ""


def _title(metadata: Mapping[str, Any], artists: tuple[str, ...]) -> str:
    """A release's title: the item's album name when it has one, else its title without
    the catalog number in brackets and the artist's name that netlabels put around it."""
    album = _text(metadata.get("album"))
    if album:
        return album
    title = _text(metadata.get("title"))
    shorter = _TAG.sub("", title).strip()
    for name in artists:
        for dash in (" - ", "- ", " \u2013 ", " \u2014 ", ": "):
            if shorter.lower().startswith((name + dash).lower()):
                shorter = shorter[len(name) + len(dash) :].strip()
                break
    shorter = _TAG.sub("", shorter).strip()
    return shorter or title


def _from_name(file: str) -> str:
    """A title for a file that names none: its name without folder, ending and number."""
    stem = file.rsplit("/", 1)[-1].rsplit(".", 1)[0].replace("_", " ")
    return " ".join(_LEADING_NUMBER.sub("", stem).split()) or stem


def _genres(metadata: Mapping[str, Any]) -> tuple[str, ...]:
    subject = metadata.get("subject")
    if isinstance(subject, str):
        subject = re.split(r"[;,]", subject)
    words = [" ".join(s.split()) for s in subject or [] if isinstance(s, str)]
    return tuple(dict.fromkeys(w for w in words if 0 < len(w) <= 40))[:5]


def read_release(doc: Any) -> Release | None:
    """A search result (or an item's ``metadata``) as a release without tracks; None for
    one without an identifier Shijhon can carry, a title or a license it uses."""
    if not isinstance(doc, Mapping):
        return None
    identifier = doc.get("identifier")
    license = license_of(doc.get("licenseurl"))
    if (
        not isinstance(identifier, str)
        or not _IDENTIFIER.fullmatch(identifier)
        or "~" in identifier
        or license is None
    ):
        return None
    artists = _names(doc.get("creator")) or ("Unknown artist",)
    title = _title(doc, artists)
    if not title:
        return None
    return Release(
        identifier,
        title,
        artists,
        _date(doc),
        license,
        genres=_genres(doc),
        label=_text(doc.get("publisher")),
    )


def _dark(data: Mapping[str, Any]) -> bool:
    """An item the Archive withdrew from view (it keeps the record and answers with it)."""
    return data.get("is_dark") is True or data.get("is_dark") == "true"


def read_item(data: Any) -> Release | None:
    """An item's metadata answer as a release with its tracks: one track for each
    recording, in the best of its formats (``_FORMATS``), by the discs and numbers its
    uploader gave when every track has them, else in the order of the files' names. None
    when it is no release the demo catalog uses (no item, a withdrawn one, another media type or
    collection, no usable license, no track)."""
    if not isinstance(data, Mapping) or not isinstance(data.get("metadata"), Mapping):
        return None
    metadata = data["metadata"]
    collections = metadata.get("collection")
    collections = collections if isinstance(collections, list) else [collections]
    if _text(metadata.get("mediatype")) != "audio" or COLLECTION not in collections:
        return None
    release = read_release(metadata)
    files = data.get("files")
    if release is None or not isinstance(files, list) or _dark(data):
        return None
    # A recording is a file the label uploaded, with the copies the Archive derived from
    # it ("original": the file they came from). Two uploads of one recording (the same
    # name with another ending) are one. Each file is looked at once.
    playable: dict[str, tuple[int, Mapping[str, Any]]] = {}  # the best copy, by recording
    described: dict[str, Mapping[str, Any]] = {}  # what the label wrote, by recording
    recordings: dict[str, None] = {}  # every recording uploaded, playable here or not
    for file in files[:MAX_FILES]:
        if not isinstance(file, Mapping) or not isinstance(file.get("name"), str):
            continue
        name = file["name"]
        uploaded = file.get("source") == "original"
        source = name if file.get("source") != "derivative" else file.get("original")
        if not isinstance(source, str) or file.get("private") == "true" or len(name) > 500:
            continue
        stem = stem_of(source)
        rank = _format(file.get("format"))
        if uploaded and (rank is not None or _recording(file.get("format"))):
            recordings[stem] = None
            described.setdefault(stem, file)
        if rank is not None and (stem not in playable or rank[0] < playable[stem][0]):
            playable[stem] = (rank[0], file)
    incomplete = len(files) > MAX_FILES
    found: list[tuple[tuple[int, int, str], Track]] = []
    for stem in recordings:
        if stem not in playable:
            incomplete = True  # a recording in no format that plays here
            continue
        _, file = playable[stem]
        about = described[stem]
        seconds = _seconds(file.get("length")) or _seconds(about.get("length"))
        if seconds is None:
            incomplete = True  # (a placeholder is a file of the song's length)
            continue
        numbered = _NUMBER.fullmatch(_text(about.get("track")) or _text(file.get("track")))
        number = int(numbered.group(1)) if numbered and int(numbered.group(1)) > 0 else None
        on_disc = _NUMBER.fullmatch(_text(about.get("disc")) or _text(file.get("disc")))
        disc = int(on_disc.group(1)) if on_disc and int(on_disc.group(1)) > 0 else 1
        rank = _format(file.get("format"))
        assert rank is not None
        name = file["name"]
        track = Track(
            track_id(release.id, stem),
            _text(about.get("title")) or _text(file.get("title")) or _from_name(stem),
            ", ".join(_names(about.get("artist")) or _names(about.get("creator")))
            or release.artist,
            seconds,
            number,
            name,
            rank[1],
            rank[2],
            _text(about.get("genre")),
            disc,
        )
        found.append(((disc, number if number is not None else 10_000, stem.lower()), track))
    if not found:
        return None
    places = [(track.disc, track.number) for _, track in found]
    if any(number is None for _, number in places) or len(set(places)) != len(places):
        # Not every track is numbered, or two share a place: the files' names give the
        # order, on one disc, and no number is claimed.
        found = [((1, 0, key[2]), replace(track, number=None, disc=1)) for key, track in found]
    found.sort(key=lambda pair: pair[0])
    if len(found) > MAX_TRACKS:
        incomplete = True
    listed = tuple(track for _, track in found[:MAX_TRACKS])
    genres = tuple(dict.fromkeys(t.genre for t in listed if t.genre))[:3] or release.genres
    return replace(release, tracks=listed, genres=genres, incomplete=incomplete)


def words(term: str) -> list[str]:
    """A search's words, as the Archive is asked for them: letters and digits only (its
    query language's signs are left out)."""
    return _WORD.findall(term)[:12]


class Paced:
    """The demo catalog's requests to the Archive: at most ``at_once`` under way, each at least
    ``apart`` seconds after the one before."""

    def __init__(self, at_once: int = 2, apart: float = 0.25) -> None:
        self._turns = anyio.Semaphore(at_once)
        self._gate = anyio.Lock()
        self._next = 0.0
        self.apart = apart

    async def __aenter__(self) -> None:
        await self._turns.acquire()
        try:
            async with self._gate:
                wait = self._next - time.monotonic()
                if wait > 0:
                    await anyio.sleep(wait)
                self._next = time.monotonic() + self.apart
        except BaseException:
            self._turns.release()
            raise

    async def __aexit__(self, *exc: object) -> None:
        self._turns.release()


class _Kept[T]:
    """Answers kept for a while, the least recently used dropped first."""

    def __init__(self, most: int) -> None:
        self.most = most
        self._kept: OrderedDict[str, tuple[float, T]] = OrderedDict()

    def get(self, key: str) -> tuple[bool, T | None]:
        found = self._kept.get(key)
        if found is None or found[0] < time.monotonic():
            self._kept.pop(key, None)
            return False, None
        self._kept.move_to_end(key)
        return True, found[1]

    def items(self) -> list[tuple[str, T]]:
        """What is kept now."""
        now = time.monotonic()
        return [(key, value) for key, (until, value) in self._kept.items() if until >= now]

    def drop(self, key: str) -> None:
        self._kept.pop(key, None)

    def clear(self) -> None:
        self._kept.clear()

    def put(self, key: str, value: T, seconds: float) -> T:
        self._kept[key] = (time.monotonic() + seconds, value)
        self._kept.move_to_end(key)
        while len(self._kept) > self.most:
            self._kept.popitem(last=False)
        return value


class _Once[T]:
    """One request under way for a key: others that ask for the same meanwhile wait for
    it and get its answer, or its failure."""

    def __init__(self) -> None:
        self._flights: dict[str, tuple[anyio.Event, list[Any]]] = {}

    async def of(self, key: str, make: Callable[[], Awaitable[T]]) -> T:
        flight = self._flights.get(key)
        if flight is not None:
            await flight[0].wait()
            if not flight[1]:  # the one that asked was cut short: this one asks
                return await self.of(key, make)
            outcome = flight[1][0]
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome  # type: ignore[no-any-return]
        done = anyio.Event()
        said: list[Any] = []
        self._flights[key] = (done, said)
        try:
            found = await make()
            said.append(found)
            return found
        except Exception as exc:
            said.append(exc)
            raise
        finally:
            del self._flights[key]
            done.set()


def _parsed(body: bytes) -> Release | None:
    """An item's metadata answer read. In a worker thread: an item with thousands of files
    takes a moment."""
    return read_item(json.loads(body))


class Archive:
    """The Archive's netlabel releases under the licenses the demo catalog uses."""

    def __init__(self, http: httpx.AsyncClient, service: Service | None = None) -> None:
        self.http = http
        self.service = service or Service()
        self.paced = Paced()
        self.requests = 0  # sent to the Archive (observable in tests)
        self._searches: _Kept[tuple[tuple[Release, ...], int]] = _Kept(KEPT_SEARCHES)
        self._items: _Kept[Release | None] = _Kept(KEPT_ITEMS)
        self._once: _Once[Any] = _Once()
        self._busy_until = 0.0

    def audio(self, release: str, file: str) -> str:
        """The address of a release's file that always works: answered with a redirect
        to the node that holds it."""
        return f"{self.service.api}/download/{release}/{quote(file, safe='/')}"

    def link(self, release: Release, track: Track) -> str:
        """The address a track's audio is asked for at (``audio``)."""
        return self.audio(release.id, track.file)

    def picture(self, release: str) -> str:
        return f"{self.service.api}/services/img/{release}"

    def _busy(self) -> None:
        left = self._busy_until - time.monotonic()
        if left > 0:  # it asked to be left alone: nothing is sent
            raise Unavailable("the Internet Archive is busy", left)

    async def _get(self, path: str, params: Mapping[str, Any], *, missing: bool = False) -> bytes:
        """The answer's body. ``missing``: None-like for an item that is not there (HTTP
        404 or 410): an empty body."""
        self._busy()
        async with self.paced:
            # (Asked again once its turn came: another request may have been told to
            # wait meanwhile, and then this one is not sent either.)
            self._busy()
            self.requests += 1
            try:
                async with self.http.stream(
                    "GET",
                    f"{self.service.api}{path}",
                    params=params,
                    headers={"accept": "application/json"},
                ) as response:
                    if response.status_code in (429, 503):
                        # As long as it says (seconds or a date), never shorter.
                        named = retry_after(response.headers.get("retry-after"))
                        wait = max(named if named is not None else BUSY_SECONDS, 1.0)
                        self._busy_until = max(self._busy_until, time.monotonic() + wait)
                        raise Unavailable("the Internet Archive is busy", wait)
                    if missing and response.status_code in (404, 410):
                        return b""
                    if response.status_code != 200:
                        raise Unavailable(f"the Internet Archive answered {response.status_code}")
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body += chunk
                        if len(body) > MAX_BYTES:
                            raise Unavailable("an answer too large to read")
            except httpx.HTTPError as exc:
                raise Unavailable(f"no answer ({type(exc).__name__})") from None
        return bytes(body)

    async def _listed(self, query: str, rows: int, page: int, sort: str) -> tuple[Any, int]:
        """One page of a search: the releases it lists (those with a license in use) and
        how many the Archive found in all."""
        key = json.dumps([query, rows, page, sort])
        known, kept = self._searches.get(key)
        if known and kept is not None:
            return kept

        async def ask() -> tuple[tuple[Release, ...], int]:
            params: list[tuple[str, Any]] = [("q", query), ("rows", rows), ("page", page)]
            params += [("fl[]", name) for name in _FIELDS]
            if sort:
                params.append(("sort[]", sort))
            params.append(("output", "json"))
            try:
                data = json.loads(await self._get("/advancedsearch.php", dict_of(params)))
            except (ValueError, RecursionError):
                raise Unavailable("an answer that is not JSON") from None
            response = data.get("response") if isinstance(data, Mapping) else None
            docs = response.get("docs") if isinstance(response, Mapping) else None
            if not isinstance(response, Mapping) or not isinstance(docs, list):
                raise Unavailable("a search answer without results")
            found = response.get("numFound")
            total = found if isinstance(found, int) and found >= 0 else len(docs)
            releases = tuple(r for r in (read_release(doc) for doc in docs[:rows]) if r is not None)
            return self._searches.put(key, (releases, total), SEARCH_SECONDS)

        found: tuple[Any, int] = await self._once.of("search " + key, ask)
        return found

    async def search(self, term: str, limit: int) -> tuple[Release, ...]:
        """Releases for ``term``, the Archive's best matches first."""
        asked = words(term)
        if not asked:
            return ()
        query = f"({' '.join(asked)}) AND {_SCOPE}"
        releases, _ = await self._listed(query, min(max(limit, 1), SEARCH_ROWS), 1, "")
        return tuple(releases)

    async def by_artist(self, name: str, page: int = 1) -> tuple[tuple[Release, ...], bool]:
        """An artist's releases, the most downloaded first, a page at a time: (the
        releases, whether more follow)."""
        said = name.replace("\\", " ").replace('"', " ").strip()
        if not said:
            return (), False
        query = f'creator:"{said}" AND {_SCOPE}'
        releases, total = await self._listed(query, ARTIST_ROWS, page, "downloads desc")
        # (The Archive matches a creator's words: only this artist's releases are theirs.)
        own = tuple(r for r in releases if any(a.casefold() == name.casefold() for a in r.artists))
        return own, total > page * ARTIST_ROWS and page < 50

    async def creators(self, start: str) -> tuple[tuple[Release, ...], bool]:
        """Releases whose creator has the words ``start``: for finding a long artist name
        again by its beginning."""
        said = " ".join(words(start))
        if not said:
            return (), False
        releases, _ = await self._listed(f"creator:({said}) AND {_SCOPE}", ARTIST_ROWS, 1, "")
        return tuple(releases), False

    async def release(self, identifier: str) -> Release | None:
        """One release with its tracks; None when the Archive has none the demo catalog uses
        under this identifier - also one it no longer has, or withdrew (kept as known to
        be gone for a while: nothing is asked for it again meanwhile)."""
        if not _IDENTIFIER.fullmatch(identifier) or "~" in identifier:
            return None
        known, kept = self._items.get(identifier)
        if known:
            return kept

        async def ask() -> Release | None:
            body = await self._get(f"/metadata/{identifier}", {}, missing=True)
            release = None
            if body:
                try:
                    release = await anyio.to_thread.run_sync(_parsed, body)
                except (ValueError, RecursionError):
                    raise Unavailable("an answer that is not JSON") from None
            return self._items.put(
                identifier, release, ITEM_SECONDS if release else MISSING_SECONDS
            )

        found: Release | None = await self._once.of("item " + identifier, ask)
        return found

    async def track(self, ident: str) -> tuple[Release, Track] | None:
        """A track by its ID, with its release."""
        identifier, mark, _ = ident.rpartition("~")
        release = await self.release(identifier) if mark else None
        track = next((t for t in release.tracks if t.id == ident), None) if release else None
        return (release, track) if release is not None and track is not None else None


_FIELDS = (
    "identifier", "title", "album", "creator", "date", "year", "licenseurl", "publisher",
    "subject",
)  # fmt: skip


def dict_of(params: list[tuple[str, Any]]) -> Any:
    """Query parameters with repeated names, as httpx sends them."""
    return httpx.QueryParams(params)

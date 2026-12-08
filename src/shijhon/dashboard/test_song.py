"""Play a test song: one catalog song through the add-ons' plan, for the Add-ons page.

An administrator types a title; the catalog in use is searched, and its first result (or
the result picked from the others) is asked of the add-ons exactly as a play of it is -
the plan's steps, the limits, the cooldowns, Diagnostics' record of the start - and the
answer's first bytes are read. The page then says which add-on answered, how fast and in
which format, with those first bytes in a player. Nothing is written into the library: a
plain stream of a catalog song never is, and the audio read here is not kept.

It tells "the add-ons do not deliver" from "my app is set up wrong": a song that plays
here and not in an app is the app's connection, not the add-on's.
"""

from __future__ import annotations

import logging
import secrets
import time
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

import anyio

from shijhon.catalog.base import TRACKS, CatalogError
from shijhon.catalog.base import search as search_only
from shijhon.catalog.model import CatalogRef, CatalogTrack
from shijhon.delivery.download_first import catalog_track
from shijhon.delivery.plays import Track
from shijhon.delivery.signals import NoSource, PinBroken

if TYPE_CHECKING:
    from shijhon.app import Services

log = logging.getLogger(__name__)

MAX_TERM = 200  # characters of what is searched for
OTHERS = 5  # other results offered to try
PREVIEW_BYTES = 1024 * 1024  # of the audio, kept for the page's player
PREVIEW_SECONDS = 4.0  # ... or what came within this time
KEPT_SECONDS = 900.0  # a result (with its audio) is kept this long for its page
# Formats by the first bytes' content type, for an answer whose bytes did not tell.
_TYPES = {
    "audio/flac": "FLAC",
    "audio/x-flac": "FLAC",
    "audio/mpeg": "MP3",
    "audio/mp3": "MP3",
    "audio/mp4": "MP4 (AAC or ALAC)",
    "audio/aac": "AAC",
    "audio/ogg": "Ogg",
    "application/ogg": "Ogg",
    "audio/opus": "Opus",
    "audio/wav": "WAV",
    "audio/x-wav": "WAV",
}
_KINDS = {"flac": "FLAC", "mp3": "MP3", "m4a": "MP4", "aac": "AAC", "alac": "ALAC",
          "ogg": "Ogg Vorbis", "opus": "Opus", "wav": "WAV"}  # fmt: skip


@dataclass(frozen=True)
class Song:
    ref: str  # the catalog track, for trying it again
    title: str
    artist: str
    album: str
    seconds: int


@dataclass
class Result:
    """What one test found. ``outcome``: "played", "no_audio" (the add-ons had none: why in
    ``reasons``), "no_results" (the catalog found no song), "catalog" (the catalog did not
    answer: ``reasons``), "no_catalog", "no_addons"."""

    term: str
    outcome: str
    at: float = field(default_factory=time.time)
    # What its audio is asked for by: a page that shows an older test gets no other's.
    id: str = field(default_factory=lambda: secrets.token_hex(8))
    song: Song | None = None
    others: tuple[Song, ...] = ()
    addon: str = ""  # the add-on that answered
    seconds: float = 0.0  # until the audio's first byte
    format: str = ""
    kbps: int | None = None
    content_type: str = ""
    steps: tuple[str, ...] = ()  # what the plan did, as Diagnostics lists it
    reasons: tuple[str, ...] = ()
    audio: bytes = field(default=b"", repr=False)
    whole: bool = False  # ``audio`` is the whole file (a short song)


def _song(track: CatalogTrack) -> Song:
    return Song(str(track.ref), track.title, track.artist, track.album_title or "", track.seconds)


def diagnostic(track: CatalogTrack) -> Track:
    """The song as a test plays it: under a name of its own (``song_id``, never the
    catalog track's), so that its link, the file it reads and the record that it was
    played are the test's alone - no listener's play of the song is found, joined, given
    priority or changed by it. Its add-on is asked for it by the catalog track's own ID
    (``own``), as a listener's play of it is, and the plan races as for a play."""
    played = catalog_track(track)
    return replace(played, song_id=f"diagnostic:{secrets.token_hex(8)}", ref=None, own=played.ref)


def _format(kind: str | None, content_type: str) -> str:
    if kind:
        return _KINDS.get(kind.lower(), kind.upper())
    return _TYPES.get(content_type, content_type or "unknown")


async def play(services: Services, term: str, pick: str = "") -> Result:
    """Search the catalog in use for ``term`` and ask the add-ons for its first song, or
    for the song ``pick`` (a catalog track of that search, by its reference)."""
    term = " ".join(term.split())[:MAX_TERM]
    catalog = services.catalog
    if catalog is None:
        return Result(term, "no_catalog")
    if not await services.sources.streaming():
        return Result(term, "no_addons")
    try:
        found = await search_only(catalog, term, OTHERS + 1, TRACKS) if term else None
        tracks = list(found.songs) if found is not None else []
        chosen: CatalogTrack | None = None
        if pick:
            ref = CatalogRef.parse(pick)
            if ref.catalog != catalog.key:
                raise CatalogError("not_found", "a song of another catalog")
            chosen = next((t for t in tracks if t.ref == ref), None) or await catalog.song(ref.id)
        elif tracks:
            chosen = tracks[0]
    except (CatalogError, ValueError) as exc:
        reason = exc.reason if isinstance(exc, CatalogError) else "not a song of the catalog"
        kind = exc.kind if isinstance(exc, CatalogError) else "not_found"
        if kind == "not_found" and not pick:  # (a catalog's way to say it found nothing)
            return Result(term, "no_results")
        return Result(term, "catalog", reasons=(f"{kind}: {reason}",))
    if chosen is None:
        return Result(term, "no_results")
    others = tuple(_song(t) for t in tracks if t.ref != chosen.ref)[:OTHERS]
    result = Result(term, "no_audio", song=_song(chosen), others=others)
    deliverer = services.deliverer
    track = diagnostic(chosen)
    known = len(deliverer.recent)
    started = time.monotonic()
    try:
        with anyio.fail_after(deliverer.settings.max_wait_seconds + 10):
            opened = await deliverer.open(track, None, purpose="play")
    except (NoSource, PinBroken) as exc:
        result.reasons = tuple(getattr(exc, "reasons", ()) or (str(exc),))
    except TimeoutError:
        result.reasons = ("no audio within the time apps wait",)
    else:
        result.seconds = time.monotonic() - started
        result.addon = opened.source
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in opened.headers}
        result.content_type = headers.get("content-type", "").split(";")[0].strip().lower()
        result.format = _format(opened.kind, result.content_type)
        result.kbps = opened.kbps
        audio = bytearray()
        try:
            # The first bytes, for the page's player: read like an app reads them, and
            # then the answer is closed as an app that stops does. Never more than the
            # player gets is held, also while a large chunk arrives.
            with anyio.move_on_after(PREVIEW_SECONDS):
                if opened.body is not None:
                    async for chunk in opened.body:
                        audio += chunk[: PREVIEW_BYTES - len(audio)]
                        if len(audio) >= PREVIEW_BYTES:
                            break
                    else:
                        result.whole = True
        except Exception as exc:  # the answer broke off: what came is shown
            log.info("test song: the audio broke off (%s)", type(exc).__name__)
        finally:
            with anyio.CancelScope(shield=True):
                await opened.close()
        result.audio = bytes(audio)
        if result.audio:  # it plays once audio came, not when an answer began
            result.outcome = "played"
        else:
            result.reasons = (f"{opened.source or 'the add-on'} answered, but no audio came",)
    # What the plan did, as Diagnostics' recent starts has it (this start is its newest
    # of the song).
    for routing in list(deliverer.recent)[known:] or list(deliverer.recent)[-1:]:
        if routing.title == track.title and routing.artist == track.artist:
            result.steps = routing.steps
            if result.outcome != "played" and routing.ended and not result.reasons:
                result.reasons = (routing.ended,)
    return result

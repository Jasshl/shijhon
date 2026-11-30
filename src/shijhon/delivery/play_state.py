"""The deliverer's state (``Deliverer``, ``delivery/playback.py``): the songs' links and the
names a song goes by, what each song was last played from, the songs a client was sent,
the files in final form that went into the library, and background work.
"""

from __future__ import annotations

import time
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

import anyio

from shijhon.delivery import finalform, pacing
from shijhon.delivery.dash import Dash
from shijhon.delivery.plays import (
    _LIBRARY_ACQUISITION,
    Known,
    Pin,
    PlaybackSettings,
    PlayFile,
    Track,
    _left_out,
    known_of,
    log,
)
from shijhon.delivery.sources import SourceRegistry
from shijhon.delivery.traces import Leftover, Routing
from shijhon.locks import KeyedLocks

if TYPE_CHECKING:
    from shijhon.delivery.bulk import BulkAcquisition
    from shijhon.delivery.retain import Retention


RECENT_ROUTINGS = 200  # routings kept for Diagnostics
MAX_PINS = 4096  # songs' links kept (past it: the expired, then the oldest go)
MAX_TWINS = 4096  # songs committed while they were played, known under both their names


@dataclass
class PlayState:
    registry: SourceRegistry
    settings: PlaybackSettings = field(default_factory=PlaybackSettings)
    clock: Callable[[], float] = time.monotonic
    _pins: dict[str, Pin] = field(default_factory=dict)
    # Links dropped after they failed, until they would have expired (``holds``).
    _lapsed: dict[str, Pin] = field(default_factory=dict)
    _resolving: KeyedLocks = field(default_factory=KeyedLocks)
    # Last representation each song was played from, and where; outlives pins so a resumed
    # play continues from the same file (at the same source first).
    _known: dict[str, Known] = field(default_factory=dict)
    # Starts background work (warm-ahead, preparation requests); set by the application.
    spawn: Callable[[Callable[[], Coroutine[Any, Any, None]]], None] | None = None
    # The urgencies of the requests under way, by song (its key): a request for a song
    # takes those already waiting at an add-on's limits for it along.
    _urgencies: dict[str, list[pacing.Urgency]] = field(default_factory=dict)
    # The songs (their keys) whose audio a client was sent: played - not merely probed
    # (HEAD), warmed or fetched for the library. The newest last; past 20,000 the oldest go.
    _heard: dict[str, None] = field(default_factory=dict)
    # (source, recording) -> until when: the add-on did not have the recording (by ISRC,
    # else the track); it is skipped for it until then.
    _misses: dict[tuple[int, str], float] = field(default_factory=dict)
    # The latest routings at byte zero, newest last (Diagnostics).
    recent: deque[Routing] = field(default_factory=lambda: deque(maxlen=RECENT_ROUTINGS))
    # The last failed routing of each song: when, and why.
    _failed: dict[str, tuple[float, list[str]]] = field(default_factory=dict)
    # What the last routing of each song that ended without audio left to try.
    _leftovers: dict[str, Leftover] = field(default_factory=dict)
    # (source, recording) -> until when: the source delivered another recording.
    _wrong: dict[tuple[int, str], float] = field(default_factory=dict)
    # The sources that failed for each song (or lacked it) in routings that ended without
    # audio, and when: a new routing of it skips them for a while.
    _failed_at: dict[str, dict[int, float]] = field(default_factory=dict)
    # Set when a song gets a new link: requests whose borrowed link failed wait for it.
    _published: dict[str, anyio.Event] = field(default_factory=dict)
    # A song committed while it was played or routed under its catalog track (``adopt``):
    # its native ID -> that track, and back. The two names are one song: one routing at a
    # time, a link found or dropped under one is found or dropped under the other, and a
    # request waiting for the song's next link under either gets it - so a request by the
    # native ID that took over the catalog play's link gets that routing's next one.
    _provisional: dict[str, str] = field(default_factory=dict)
    _committed: dict[str, str] = field(default_factory=dict)
    # Joins DASH and HLS links into files (None: neither is played, for ``dash_off``'s
    # reason; DASH alone may be turned off: ``Dash.dash_off``).
    dash: Dash | None = None
    dash_off: str = "it is not set up"
    bulk: BulkAcquisition | None = None
    # Audio streamed in full replaces the song's placeholder (``delivery/retain.py``).
    retention: Retention | None = None
    # A silent placeholder's size by its library-relative path (None: not there), set by the
    # application: a FLAC file served in final form never has that size (``finalform``).
    # It reads the disk: only ever called in a worker thread (``_silent``).
    silent_size: Callable[[str], int | None] | None = None
    # The plans of the files served in final form, by the add-on's file (its source, track,
    # size and strong ETag - without one, its link) and what it is made the song's file
    # with: later links to the same file need not read its first bytes again. The newest
    # last.
    _plans: OrderedDict[tuple[Any, ...], finalform.Plan] = field(default_factory=OrderedDict)
    # The files in final form that went into the library byte for byte, as their plays
    # were sent them (``kept_exactly``), by their songs and what named them. Such a file
    # is the library's from then on: requests of its plays, and requests that name it, go
    # to Navidrome as any library song's do. In memory only - after a restart Shijhon
    # holds no file of a play, and a request that names one of its tags is Navidrome's
    # too (``Interceptor``).
    _exact: OrderedDict[str, set[str]] = field(default_factory=OrderedDict)
    # The add-ons (by their source's ID) whose audio last came without a strong ETag: no
    # second answer of theirs can be told to be of a first one's file, so none is asked
    # for beside it (``_cold``).
    _tagless: set[int] = field(default_factory=set)

    def joined_off(self, transport: str) -> str | None:
        """Why a link of ``transport`` ("dash", "hls") is not joined into a file, or None
        when it is."""
        if self.dash is None:
            return self.dash_off
        if transport == "dash":
            return self.dash.dash_off
        return None

    def _names(self, song_id: str) -> tuple[str, ...]:
        """The names the song's link is kept under: ``song_id``, and its other one."""
        twin = self._provisional.get(song_id) or self._committed.get(song_id)
        return (song_id,) if twin is None else (song_id, twin)

    def _routing_lock(self, song_id: str) -> AbstractAsyncContextManager[None]:
        """The lock of the song's routing: one under both its names."""
        return self._resolving.hold(self._provisional.get(song_id, song_id))

    def pinned(self, song_id: str) -> Pin | None:
        pin = self._pins.get(song_id)
        if pin is None:
            return None
        if pin.wrong is not None:  # another recording: not the song's link
            self.forget(song_id, pin)
            return None
        if self._expired(pin):
            self.forget(song_id, pin)
            return None
        return pin

    def _expired(self, pin: Pin) -> bool:
        return self.clock() - pin.created > self.settings.pin_ttl_seconds or (
            pin.info.expires_at is not None and time.time() > pin.info.expires_at - 5
        )

    def forget(self, song_id: str, pin: Pin | None = None) -> None:
        """Drop the song's link - only ``pin`` when given: a request whose link failed late
        must not drop the newer link another request found meanwhile. Such a link, not
        expired, is still the song's for ``holds`` until it would have expired (its
        request looks for a new one to the same file)."""
        for name in self._names(song_id):
            if pin is None or self._pins.get(name) is pin:
                self._pins.pop(name, None)
                if pin is not None and pin.wrong is None and not self._expired(pin):
                    self._lapsed.pop(name, None)  # newest last: the oldest go first
                    self._lapsed[name] = pin
                    while len(self._lapsed) > MAX_PINS:
                        self._lapsed.pop(next(iter(self._lapsed)))

    def holds(self, track: Track) -> bool:
        """Whether the song has a link (under its native ID or its catalog track) that has
        not expired: kept, or dropped after it failed - a play's request is looking for a
        new link to its file then, which others of it wait for."""
        for name in (track.song_id, track.ref):
            if not name:
                continue
            if self.pinned(name) is not None:
                return True
            lapsed = self._lapsed.get(name)
            if lapsed is not None and not self._expired(lapsed):
                return True
            self._lapsed.pop(name, None)
        return False

    def in_library(self, track: Track) -> None:
        """The song's audio was put in the library: its links are forgotten - unless a
        client was sent its audio (``played``), or a request for it is being opened (a
        play whose first bytes are not there yet). Then they stay until they expire, so
        that a play going on keeps its file for its later ranges: the library's copy may
        be another file (a download's, tagged on its own; one copied out of a DASH link's
        file; a format not served in its final form)."""
        if self.played(track) or self._urgencies.get(track.key):
            return
        self.forget(track.song_id)
        if track.ref:  # its link from before its commit
            self.forget(track.ref)

    def kept_exactly(self, track: Track, validator: str) -> None:
        """The song's library file is the file in final form named ``validator``
        (``Final.validator``), not a byte changed: what its plays were sent. That file is
        the library's from here on, whatever is done to the library's file later (its tags
        corrected in place, or by a file put in its place): no earlier file of the song's
        any more (``retired``)."""
        named = self._exact.pop(track.key, set())
        named.add(validator)
        self._exact[track.key] = named
        while len(self._exact) > 20000:
            self._exact.popitem(last=False)

    def retired(self, track: Track, file: PlayFile | None) -> bool:
        """Whether the file a play is of (or a request names) went into the library as it
        is: Navidrome answers for it."""
        named = self._exact.get(track.key)
        if not named or file is None:
            return False
        if file.representation is None and file.dash is not None:
            return str(file.dash.etag) in named
        final = file.known.final
        return final is not None and final.validator in named

    def revived(self, track: Track) -> None:
        """The song is a placeholder (again): what went into its library file before says
        nothing of the files its plays are sent now."""
        self._exact.pop(track.key, None)

    def known(self, song_id: str, ref: str | None = None) -> Known | None:
        """The representation the song was last played from (also under its catalog
        track, before its commit), when its format is known."""
        for key in (song_id, ref):
            found = self._known.get(key) if key else None
            if found is not None and found.kind is not None:
                return found
        return None

    def answered_with(self, track: Track, tags: frozenset[str]) -> bool:
        """Whether the file the song was last played from at the add-ons, or its link's,
        has one of these strong entity tags: the tag Shijhon passed on with its answers
        (``_answer``)."""
        for name in dict.fromkeys(n for n in (*self._names(track.song_id), track.ref) if n):
            known, pin = self._known.get(name), self._pins.get(name)
            if (known is not None and known.tag in tags) or (
                pin is not None and known_of(pin).tag in tags
            ):
                return True
        return False

    def adopt(self, provisional: str, song_id: str) -> None:
        """A play under the catalog track (``provisional``) carries its pin and
        representation over to the song's native ID, so seeks continue from the same source.
        The provisional entry stays for requests still using it - and while the song is in
        use under it (a link, a routing going on, a request waiting for its next link), the
        two names are one song from here on (``_names``)."""
        in_use = (
            provisional in self._pins
            or provisional in self._published
            or self._resolving.held(provisional)
        )
        if provisional != song_id and in_use and self._provisional.get(song_id) != provisional:
            self._provisional.pop(song_id, None)  # newest last: the oldest go first
            self._provisional[song_id] = provisional
            self._committed[provisional] = song_id
            if len(self._provisional) > MAX_TWINS:
                self._trim_names()
        pin = self.pinned(provisional)
        if pin is not None and self.pinned(song_id) is None:
            pin.song_id = song_id
            self._remember(song_id, pin)
        known = self._known.get(provisional)
        if known is not None and song_id not in self._known:
            self._learned(song_id, known)

    def _trim_names(self) -> None:
        """Past MAX_TWINS the oldest pairs of names go - those not in use: a pair with a
        link, a routing going on or a request waiting stays one song (apart, its two names
        would have a lock and a link each)."""
        for native, ref in list(self._provisional.items()):
            if len(self._provisional) <= MAX_TWINS:
                break
            in_use = (
                self._resolving.held(ref)
                or any(name in self._published for name in (native, ref))
                or any(self.pinned(name) is not None for name in (native, ref))
            )
            if not in_use:
                del self._provisional[native]
                if self._committed.get(ref) == native:
                    del self._committed[ref]

    def _remember(self, song_id: str, pin: Pin) -> None:
        if (left_out := _left_out()) and (
            (current := self.pinned(song_id)) is not None and current.source.id in left_out
        ):
            # A download's link, while the song's link is at a source downloads do not use
            # (a play's): kept by the download alone - the play goes on with its own file.
            return
        for name in self._names(song_id):  # (under both its names, once it was committed)
            self._pins.pop(name, None)  # newest last: past MAX_PINS the oldest go first
            self._pins[name] = pin
            self._lapsed.pop(name, None)
            published = self._published.pop(name, None)
            if published is not None:  # requests waiting for the song's next link
                published.set()
        if len(self._pins) > MAX_PINS:
            for key in list(self._pins):  # ``pinned`` drops expired and rejected links
                self.pinned(key)
            while len(self._pins) > MAX_PINS:  # all still valid: the oldest go
                self._pins.pop(next(iter(self._pins)))

    def _learned(self, song_id: str, known: Known) -> None:
        if _left_out() or _LIBRARY_ACQUISITION.get():
            # (A download that left sources out: what a play of the song knows of its file
            # - perhaps at one of them - stays as it is.)
            return
        self._known.pop(song_id, None)
        self._known[song_id] = known
        while len(self._known) > 20000:
            self._known.pop(next(iter(self._known)))

    def played(self, track: Track) -> bool:
        """Whether the song was played from the add-ons, as far as is remembered: a client
        was sent its audio (before or after its commit). A probe (HEAD), a warm-ahead or a
        download-first fetch leaves a link and what is known of the file, but is no play
        (a download that leaves add-ons out leaves neither while the song's link is at one
        of them)."""
        return track.key in self._heard

    def promote(self, key: str) -> None:
        """The song ``key`` is the one being played now (the client's report, its saved
        queue): requests for it under way - a fetch ahead, a warm-ahead - go first at the
        add-ons' limits from now on."""
        for urgency in self._urgencies.get(key, ()):
            urgency.raise_to(pacing.PLAY)

    def background(self, work: Callable[[], Awaitable[Any]]) -> None:
        """Run ``work`` in the application's background task group (if there is one)."""
        if self.spawn is None:
            return

        async def run() -> None:
            try:
                await work()
            except Exception as exc:
                log.info("background work failed: %s", type(exc).__name__)

        self.spawn(run)

    def _noted_head(self, pin: Pin, head: bytes) -> None:
        pin.head = head
        known = self._known.get(pin.song_id)
        if known is not None and (known.source_id, known.size, known.link) == (
            pin.source.id, pin.size, pin.info.url
        ):  # fmt: skip
            self._known[pin.song_id] = replace(known, head=head)

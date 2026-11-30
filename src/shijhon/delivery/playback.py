"""Streaming placeholder audio from add-ons.

- **Resolution**: the add-ons' plan (``SourceRegistry``: their order, in steps), skipping
  disabled and cooling ones. For a song someone waits for, the add-ons of a step start
  together, each within the step's time; the first audio plays and the others are
  stopped, and a step that ends without audio leads to the next (``_run_plan``). Other
  requests - fetches ahead, warm-ahead, downloads, probes - ask one add-on at a time in
  the plan's order. With ``ready_checks`` the add-ons that can tell are asked whether they
  have the song ready: one that has goes ahead, one that has not goes last.
- **Pinning**: a play is pinned to one representation — the source's URL, and its strong
  ETag (sent as ``If-Match``) and size once seen. Seeks (non-zero ranges) never switch to
  another file: a play continuing after its pin expired or its link stopped working (a
  paused song) is re-resolved at the source it started from first, then at the others,
  and each is accepted only with the same representation (size and ETag). A new
  representation is taken only at byte zero.
- **Ranges** pass through; a source that ignores ``Range`` is sliced to the requested
  range; ``HEAD`` is answered from a one-byte ranged GET (some sources refuse HEAD).
- **Final form**: a placeholder's audio in MP3, native FLAC, M4A, Ogg Opus or Ogg Vorbis is
  sent as the song's library file - the add-on's audio with the placeholder's tags written
  in (``delivery/finalform.py``). Its size, ranges and entity tag are that file's own: a
  request's range is resolved against it and mapped to the spans of the add-on's file
  (``delivery/formed.py``), while the link stays pinned to the add-on's own size and ETag.
  A joined DASH file is answered from a copy tagged the same way. Fetches for the library
  and downloads get the add-on's file as it is.
- **DASH links** (``delivery.dash``) answer as a ranged source would: served at once as
  the song's library file, assembled while the segments arrive (``delivery.native``; one
  MP4 file of the segments where that cannot be), or joined into one file first.
- **Cooldowns** after a source reports a rate limit, and after errors in a row.
- **Limits per add-on** (``pacing``): what one add-on is sent in all - its API requests
  a second, its audio requests being opened at once - with the song being played first. A
  wait there is part of the request's budget; one that runs out there is a timeout that is
  not the add-on's failure.
- **Misses** are remembered (an add-on that said it lacks a recording is not asked for it
  again for a while), and so are timeouts: an add-on that keeps timing out cools down.
- **A request's own test** of the audio (``Deliverer.open``'s ``accept``: a listener's
  minimum quality, say): audio it refuses is passed over like another recording - the
  routing goes on to the next source, in the same order and budget - but the link stays,
  and the add-on is not held to have failed.
- **Diagnostics**: a play that ends without audio is logged with the reason and the time
  of each step at each source (a routing trace); so is a play served by a fallback. The
  latest routings are kept for the dashboard's Diagnostics (``Deliverer.recent``), each
  play's with a trace of what happened later in it (``traces.PlayTrace``, filled by the
  interceptor).

``Deliverer`` is composed of its parts, each in its own module: its state
(``play_state``), answers from held files (``held``), the add-ons' outcomes and budgets
(``outcomes``), final form (``forming``), DASH links (``joining``), requests and their
answers (``answering``), resolution at a source (``resolving``), a play's plan and race
(``racing``) and routing (``routing``). The values they share are in ``plays``,
``ranges``, ``signals`` and ``traces``.
"""

from __future__ import annotations

import time
from dataclasses import replace

import anyio

from shijhon.delivery import conditions
from shijhon.delivery.addon import AddonError
from shijhon.delivery.held import HeldFiles
from shijhon.delivery.plays import (
    _ACCEPT,
    _FINAL,
    _KEEPS,
    _LIBRARY_ACQUISITION,
    _NOT_FOR_DOWNLOAD,
    _PLAY,
    _TAGS_FROM,
    _WAITED,
    Accept,
    Opened,
    PlayFile,
    Track,
    log,
)
from shijhon.delivery.ranges import ByteRange
from shijhon.delivery.routing import Router
from shijhon.delivery.signals import NoSource, PinBroken, _Shared
from shijhon.delivery.sources import Source
from shijhon.delivery.traces import _FILE_PLAYS, _TRACE, Departure, Routing, Trace

_PURPOSES = {
    "play": "play",
    "ahead": "fetch ahead",
    "alone": "fetch ahead",
    "warm": "warm-ahead",
    "download": "download",
}


class Deliverer(Router, HeldFiles):
    async def open(
        self,
        track: Track,
        range_header: str | None,
        *,
        head: bool = False,
        budget: float | None = None,
        purpose: str = "play",
        waited: float = 0.0,
        departure: Departure | None = None,
        resume: bool = False,
        heard: bool = True,
        download: bool = False,
        accept: Accept | None = None,
        play: PlayFile | None = None,
        raw: bool = False,
    ) -> Opened:
        """``purpose``: "play", "warm", "ahead" (a client's fetch ahead) or "alone"
        (a fetch ahead that waited out its turn: the primary alone, no fallbacks).
        ``waited``: how long the client has waited already (its turn): the wait cap counts
        it. ``departure``: set by the caller when the client leaves before its answer.
        ``resume``: continue the song's routing that ended without audio a moment ago (a
        download-first fetch whose request now streams the source format) - the sources
        its wait cap cut short first, then those it did not try - instead of a new one.
        ``heard``: the audio goes to a client (False: it is fetched for the library - a
        download-first fetch, which is no play of the song). ``download``: a download-first
        fetch, which does not use the sources that ask not to be used for downloads
        (``not_for_downloads``). ``accept``: the request's own test of the audio at byte
        zero, by the format and bitrate its first bytes tell (None: it will do; else why
        not) - audio it refuses is passed over for the next source (``_Refused``). ``play``:
        the listener's play the request continues: its later ranges are held to its file.
        ``raw``: the add-on's file as it is, never in final form - audio that is converted
        for the client, and may be handed over to be put in the library on its way."""
        requested_range = ByteRange.parse(range_header)
        if (
            requested_range is not None
            and not requested_range.at_zero
            and not head
            and not download
            and heard
            and (held := await self._from_held(track, requested_range, play)) is not None
        ):
            return held
        playing = _PLAY.set(play)
        started = self.clock()
        trace = Trace(started - waited)
        if waited >= 0.5:
            trace.add(f"waited {waited:.1f}s for its turn")
        excluded = await self.not_for_downloads() if download else ()
        notes = tuple((s.id, f"{s.name}: not used for downloads ({why})") for s, why in excluded)
        for _, note in notes:
            trace.add(note)
        token = _TRACE.set(trace)
        unused = _NOT_FOR_DOWNLOAD.set(notes)
        tested = _ACCEPT.set(accept)
        keeps = _KEEPS.set(
            heard and not head and not download and purpose != "warm"
            and not _LIBRARY_ACQUISITION.get()
        )  # fmt: skip
        listener = heard and not download and not _LIBRARY_ACQUISITION.get()
        waited_on = _WAITED.set(listener)
        tags_from = _TAGS_FROM.set(anyio.current_time())
        # (Every request a client may make of a placeholder's audio - its play, its probe,
        # its warm-ahead - is answered with the same file. Without tags - no placeholder -
        # only a play that began in final form goes on in it.)
        formed_as = _FINAL.set(
            (track.tags, track.placeholder, track.coming) if listener and not raw else None
        )
        # (What it was for, in Diagnostics: a fetch for downloads or the library is no play.)
        shown = purpose if listener or purpose != "play" else "download"
        requested = ByteRange.parse(range_header)
        starts = not head and (requested is None or requested.at_zero)
        try:
            native: str | None = None
            ref = track.ref
            if ref is not None and ref != track.song_id and self.pinned(track.song_id) is None:
                # The song was played (or warmed) before its commit: that play continues,
                # with its routing and source - and a seek after its pin expired still only
                # accepts the representation it started with.
                joins = self.pinned(ref) is None and self._resolving.held(ref)
                # (Once the two names are one song, the request stays under its own: the
                # lock, the links and a shared failure are both names' already - and what
                # is known of the play it continues is kept under the native ID.)
                if joins and track.song_id not in self._provisional:
                    native, track = track.song_id, replace(track, song_id=ref)
                else:
                    self.adopt(ref, track.song_id)
            try:
                opened = await self._open(
                    track, range_header, head=head, budget=budget, purpose=purpose,
                    waited=waited, resume=resume,
                )  # fmt: skip
            except (NoSource, PinBroken) as exc:
                at_zero = requested is None or requested.at_zero
                self._no_audio(track, shown if at_zero else "seek", trace, exc, departure)
                if at_zero and isinstance(exc, NoSource) and not isinstance(exc, _Shared):
                    # The sources a download did not use are left to try: a stream
                    # continuing its routing (in the song's own format) may use them.
                    order = trace.left.order
                    order += [s.id for s, _ in excluded if s.id not in order]
                    self._left_over(track.song_id, trace.left)
                    if purpose != "warm":  # a client's request (its retry skips them)
                        self._sources_failed(track, trace.left)
                raise
            if native is not None and ref is not None:
                self.adopt(ref, native)
            if requested is None or requested.at_zero:
                self._failed_at.pop(track.key, None)  # it plays: a later routing tries all
        finally:
            _PLAY.reset(playing)
            _FINAL.reset(formed_as)
            _WAITED.reset(waited_on)
            _TAGS_FROM.reset(tags_from)
            _KEEPS.reset(keeps)
            _ACCEPT.reset(tested)
            _NOT_FOR_DOWNLOAD.reset(unused)
            _TRACE.reset(token)
            trace.ended_at = self.clock()
            trace.over.set()
        if starts:
            self._served(track, shown, trace, opened, departure)
        if heard and not head and purpose != "warm" and opened.status in (200, 206):
            self._heard.pop(track.key, None)  # a client was sent its audio: it is played
            self._heard[track.key] = None
            while len(self._heard) > 20000:
                self._heard.pop(next(iter(self._heard)))
        return opened

    def as_received(self, opened: Opened) -> Opened | None:
        """A whole answer as the add-on sent it, for audio that is handed on to be
        converted: ``opened`` itself when it is the add-on's file as it is; for an answer
        in final form (not sent to anyone yet), the add-on's own answer it is read from,
        from its start - the same request, nothing asked again. None: not to be had so."""
        if opened.final is None:
            return opened
        pin, body = opened.pin, opened.raw() if opened.raw is not None else None
        if pin is None or body is None:
            return None
        kind = pin.content_type or "application/octet-stream"
        headers = [(b"content-type", kind.encode()), (b"accept-ranges", b"bytes")]
        if pin.etag:
            headers.append((b"etag", conditions.wire(pin.etag)))
        if pin.size is not None:
            headers.append((b"content-length", str(pin.size).encode()))
        return replace(
            opened, status=200, headers=headers, body=body, final=None, capture=None,
            peek=None, raw=None,
        )  # fmt: skip

    def _served(
        self,
        track: Track,
        purpose: str,
        trace: Trace,
        opened: Opened,
        departure: Departure | None,
    ) -> None:
        """The source actually used, when a play (or warm-ahead) starts; with the steps
        before it when it was not the first source asked."""
        elapsed = self.clock() - trace.started
        # (Its entry, which what happens later in its play is noted on.)
        opened.routing = self._noted(track, purpose, trace, opened.source or "?", elapsed, "")
        steps = f": {'; '.join(trace.steps)}" if trace.steps else ""
        if departure is not None and departure.at is not None:
            log.info(
                "no audio for %r (%s): the client left after %.1fs%s; the routing went on:"
                " first byte from %s after %.1fs",
                track.title,
                _PURPOSES.get(purpose, purpose),
                departure.at - trace.started,
                steps,
                opened.source or "?",
                elapsed,
            )
            return
        length = "" if opened.length is None else f", length {opened.length:.1f}s"
        log.info(
            "%s %r from %s (first byte after %.1fs%s%s)",
            {
                "play": "playing",
                "ahead": "fetched ahead",
                "alone": "fetched ahead",
                "download": "fetched",
            }.get(purpose, "warmed"),
            track.title,
            opened.source or "?",
            elapsed,
            length,
            steps,
        )

    def _no_audio(
        self,
        track: Track,
        purpose: str,
        trace: Trace,
        exc: NoSource | PinBroken,
        departure: Departure | None,
    ) -> None:
        """A play (or fetch ahead, warm-ahead, seek) that ends without audio: why, and each
        step with its source and time."""
        elapsed = self.clock() - trace.started
        why = (
            trace.ended
            or ("; ".join(exc.reasons) if isinstance(exc, NoSource) else str(exc))
            or "no source to try"
        )
        left = departure is not None and departure.at is not None
        if departure is not None and departure.at is not None:
            why = f"the client left after {departure.at - trace.started:.1f}s; then {why}"
        # (A client that left got no file either: a start without audio, as it was.)
        on_file = _FILE_PLAYS.get() and not left
        if purpose != "seek":
            self._noted(track, purpose, trace, "", elapsed, why, file=on_file)
        steps = "; ".join(trace.steps) or "no source was asked"
        log.info(
            "%s for %r (%s) after %.1fs: %s; %s",
            "no audio at the add-ons" if on_file else "no audio",
            track.title,
            _PURPOSES.get(purpose, purpose),
            elapsed,
            why,
            steps,
        )

    def _noted(
        self,
        track: Track,
        purpose: str,
        trace: Trace,
        served: str,
        seconds: float,
        ended: str,
        *,
        file: bool = False,
    ) -> Routing:
        """A routing at byte zero, kept for Diagnostics (its steps name no links)."""
        routing = Routing(
            time.time() - seconds, track.title, track.artist, purpose, served, seconds,
            tuple(trace.steps), ended, file,
        )  # fmt: skip
        self.recent.append(routing)
        return routing

    async def not_for_downloads(self) -> tuple[tuple[Source, str], ...]:
        """The enabled sources a download-first fetch does not use, in their order, each
        with why: those whose manifest asks not to be used for downloads
        (``allowDownloads``), and those whose manifest is not known (what they ask is not
        known either; their attempt would need it): not read yet while they cool down, or
        not readable within the availability checks' timeout. Each manifest is read once
        (``Addon.manifest``), all at the same time."""
        sources = await self.registry.streaming()
        why: dict[int, str] = {}
        unknown = "its manifest could not be read"

        async def look(source: Source) -> None:
            manifest = source.addon.known
            if manifest is None and self.registry.cooling(source.id):
                why[source.id] = "it cools down, and its manifest is not known"
                return
            why[source.id] = unknown  # until read (also when the time runs out)
            try:
                manifest = manifest or await source.addon.manifest()
            except AddonError as exc:  # (a sign-in it says it needs: as at a play's read)
                if exc.kind == "sign_in":
                    self._source_error(source, exc)
                return
            except Exception:
                return
            if manifest.downloads:
                del why[source.id]
            else:
                why[source.id] = "the add-on asks this"

        with anyio.move_on_after(max(0.1, self.settings.availability_timeout_seconds)):
            async with anyio.create_task_group() as group:
                for source in sources:
                    group.start_soon(look, source)
        return tuple((s, why[s.id]) for s in sources if s.id in why)

    async def prewarm(self, track: Track) -> bool:
        """Warm-ahead: open the first byte of a track before its play, with the same routing.
        The pin is kept for that play, and slow sources, and those that prepare a song before
        they can deliver it, get time to prepare the audio."""
        if self.pinned(track.song_id) is not None:
            return True
        try:
            opened = await self.open(
                track,
                "bytes=0-0",
                budget=self.settings.warm_ahead_budget_seconds,
                purpose="warm",
            )
        except (NoSource, PinBroken):
            return False
        await opened.close()
        return opened.status in (200, 206)

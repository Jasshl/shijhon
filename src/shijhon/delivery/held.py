"""Answers from a play's held file (``delivery/retain.py``): a play's later ranges, and
requests that name its file, served from the copy its audio was read into.
"""

from __future__ import annotations

from typing import Any

import anyio

from shijhon.delivery import conditions
from shijhon.delivery.formed import Final
from shijhon.delivery.play_state import PlayState
from shijhon.delivery.plays import Known, Opened, PlayFile, Track, log
from shijhon.delivery.ranges import ByteRange, _range_headers


class HeldFiles(PlayState):
    def _held_names(self, track: Track) -> tuple[str, ...]:
        """The names a song's held files are kept under (``retention``)."""
        return tuple(dict.fromkeys(n for n in (*self._names(track.song_id), track.ref) if n))

    def holds_file(self, track: Track, play: PlayFile, range_header: str | None) -> bool:
        """Whether Shijhon holds the play's own file over the range asked, as
        ``held_answer`` serves it: the file the play's first answer filled, its bytes
        written over the whole range (to the file's end when the range is open), or the
        whole DASH file it was read from, still kept."""
        requested = ByteRange.parse(range_header)
        if requested is None:
            return False
        if requested.start is None:
            # Its last bytes: resolved over the size of the play's own file.
            kept_now = play.dash if play.representation is None else None
            length = kept_now.size if kept_now is not None else play.known.length
            span = requested.resolve(length) if length else None
            if span is None:
                return False
            requested = ByteRange(span[0], None)
        assert requested.start is not None
        if play.representation is None:
            kept = play.dash
            if kept is None or self.dash is None:
                return False
            return requested.start < kept.size and self.dash.whole(kept)
        retention = self.retention
        if retention is None or not retention.holding:
            return False
        found = retention.held(
            self._held_names(track),
            lambda r: bool(r == play.representation),
            requested.start,
            requested.end,
        )
        if found is None:
            return False
        retention.release(found[0])  # (only looked at: the answer leases it again)
        return True

    def held_start(self, track: Track, play: PlayFile, size: int) -> tuple[bytes, int] | None:
        """The first ``size`` bytes of the play's held file (all of a smaller one) and its
        size, when they are written; read in the caller's thread. None: not held so."""
        retention = self.retention
        if play.representation is None or retention is None or not retention.holding:
            return None
        found = retention.held(
            self._held_names(track), lambda r: bool(r == play.representation), 0, size - 1
        )
        if found is None:
            return None
        entry, end = found
        try:
            head = retention.start_of(entry, end + 1)
            return (head, entry.total) if head is not None and entry.total else None
        finally:
            retention.release(entry)

    def held_named(self, track: Track, tags: frozenset[str]) -> PlayFile | None:
        """The file Shijhon holds whole of the song - what an answer filled, or the DASH
        file it keeps of the representation the song was last played from - that one of
        ``tags`` (strong entity tags) names: as a play of it, for a request that names it
        when Shijhon knows no play of it. None: none."""
        names = self._held_names(track)
        last = next((k for n in names if (k := self._known.get(n)) is not None), None)
        retention = self.retention
        if retention is not None and retention.holding:
            found = retention.held(names, lambda r: r.validator in tags, 0, None)
            if found is not None:
                entry = found[0]
                retention.release(entry)  # (only looked at: the answer leases it again)
                representation = entry.representation
                same = last is not None and last.tag == representation.validator
                form: Final | None = representation.form
                # (The add-on's file by its own size and tag, the output by the form's.)
                size, etag = (
                    (representation.total, representation.validator)
                    if form is None
                    else form.source
                )
                known = Known(
                    size, etag, representation.source,
                    representation.track_id, last.kind if same and last else None,
                    last.kbps if same and last else None,
                    content_type=last.content_type if same and last else None,
                    final=form, plain=form is None,
                )  # fmt: skip
                return PlayFile(None, representation, fixed=known)
        # A DASH file is the song's when the song was last played from it (its tag is of its
        # bytes; the files Shijhon keeps are of every song).
        if last is None or last.tag is None or last.tag not in tags or self.dash is None:
            return None
        kept = self.dash.named(frozenset({last.tag}))
        return None if kept is None else PlayFile(None, None, kept, fixed=last)

    async def held_answer(
        self, track: Track, range_header: str | None, play: PlayFile
    ) -> Opened | None:
        """A range of the play's own file from what Shijhon holds of it, also from byte zero
        (its start asked again: ``Interceptor._again``); None when it no longer holds it."""
        requested = ByteRange.parse(range_header)
        if requested is None:
            return None
        return await self._from_held(track, requested, play)

    def _from_dash_file(
        self, track: Track, kept: Any, known: Known, first: int, last: int | None
    ) -> Opened | None:
        """A range of the whole DASH file a play was read from, while it is kept."""
        if self.dash is None or first >= kept.size:
            return None
        end = kept.size - 1 if last is None else min(last, kept.size - 1)
        reader = self.dash.reading(kept, first, end)  # (it stays until the answer's close)
        if reader is None:
            return None
        headers = [
            (b"content-type", kept.content_type.encode()),
            (b"accept-ranges", b"bytes"),
            (b"etag", kept.etag.encode()),
            *_range_headers(first, end, kept.size),
        ]
        log.info(
            "%r from byte %d: from the DASH file Shijhon keeps of its play", track.title, first
        )
        return Opened(
            206, headers, reader.__aiter__(), reader.aclose, "held audio",
            kind=known.kind, kbps=known.kbps,
        )  # fmt: skip

    async def _from_held(
        self, track: Track, requested: ByteRange, play: PlayFile | None = None
    ) -> Opened | None:
        """A later range of a play served from the file Shijhon holds of it (an answer read
        on, ranges kept: ``retention``; or the whole DASH file it was read from) - before
        any link is asked for, so also when the song's link expired and no add-on gives that
        file again. Only the play's own file: the one its first answer filled (``play``);
        for a play Shijhon does not know (a restart), the representation the song was last
        played from (its add-on, track, size and strong ETag - without one, its link, or
        its first bytes). The file is leased from when it is chosen to the answer's
        close."""
        length: int | None = None  # (a suffix: the file's last so many bytes)
        if requested.start is None:
            # Its last bytes: resolved over the size of the play's own file, which what
            # the play is known by tells.
            known_now = play.known if play is not None else None
            if known_now is None:
                names_now = self._held_names(track)
                known_now = next(
                    (k for n in names_now if (k := self._known.get(n)) is not None), None
                )
            kept_now = play.dash if play is not None and play.representation is None else None
            length = kept_now.size if kept_now is not None else None
            if length is None and known_now is not None:
                length = known_now.length
            span = requested.resolve(length) if length else None
            if span is None:
                return None
            requested = ByteRange(span[0], None)
        assert requested.start is not None
        first, last = requested.start, requested.end
        if play is not None and play.representation is None:
            if play.dash is None:
                return None  # (its first answer filled no file: nothing held of it)
            return self._from_dash_file(track, play.dash, play.known, first, last)
        retention = self.retention
        if retention is None or not retention.holding:
            return None
        names = self._held_names(track)
        found: tuple[Any, int] | None = None
        if play is not None:
            known = play.known
            found = retention.held(names, lambda r: bool(r == play.representation), first, last)
        else:
            known_found = next((k for n in names if (k := self._known.get(n)) is not None), None)
            if known_found is None or known_found.length is None:
                return None
            known = known_found
            by_start: list[Any] = []

            def same(representation: Any) -> bool:
                if (representation.source, representation.track_id, representation.total) != (
                    known.source_id, known.track_id, known.length
                ):  # fmt: skip
                    return False
                if known.final is not None:  # (the output it was served: by its own name)
                    return bool(representation.validator == known.final.validator)
                if representation.form is not None:
                    return False  # (the song's final form: not what this play was served)
                if known.etag:
                    return bool(representation.validator == known.etag)
                if known.link and representation.validator == f"link {known.link}":
                    return True
                by_start.append(representation)  # (to be read: its first bytes)
                return False

            found = retention.held(names, same, first, last)
            if found is None and by_start and known.head:
                # Without a validator: the held file whose first bytes are the play's.
                for representation in by_start:

                    def this(r: Any, rep: Any = representation) -> bool:
                        return bool(r == rep)

                    candidate = retention.held(names, this, first, last)
                    if candidate is None:
                        continue
                    try:
                        start = await anyio.to_thread.run_sync(
                            retention.start_of, candidate[0], len(known.head)
                        )
                    except BaseException:
                        retention.release(candidate[0])  # (canceled, or failed: not served)
                        raise
                    if start == known.head:
                        found = candidate
                        break
                    retention.release(candidate[0])
        if found is None:
            return None
        entry, end = found
        try:
            total = entry.total
            assert total is not None  # (held only covers a file of a known size)
            headers = [
                (b"content-type", (known.content_type or "application/octet-stream").encode()),
                (b"accept-ranges", b"bytes"),
                *([(b"etag", conditions.wire(known.tag))] if known.tag else []),
                *_range_headers(first, end, total),
            ]
            body, close = retention.serve(entry, first, end)  # (the lease is the answer's now)
        except BaseException:
            retention.release(entry)
            raise
        log.info("%r from byte %d: from the audio Shijhon holds of its play", track.title, first)
        # (Its format and bitrate as the play knew them: a request for a format the file
        # meets stays a plain stream.)
        opened = Opened(206, headers, body, close, "held audio", kind=known.kind, kbps=known.kbps)
        opened.final = known.final
        if play is None:  # (a play it begins goes on with this file)
            opened.file = PlayFile(None, entry.representation, fixed=known)
        return opened

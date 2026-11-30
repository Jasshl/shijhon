"""Asking an add-on for audio and taking its answer: the request on a link, the length
check, a continuing play held to its file, and the answer passed on - sliced to the
range, captured for the keep.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
from typing import Any

import anyio
import httpx

from shijhon.delivery import conditions, formed, hls, pacing
from shijhon.delivery.addon import NEEDS_SIGN_IN, sign_in_needed
from shijhon.delivery.formed import Final
from shijhon.delivery.joining import Joining
from shijhon.delivery.length import PEEK_BYTES, audio_kind, audio_length, complete, peek
from shijhon.delivery.netpolicy import denied
from shijhon.delivery.outcomes import _wrong_key
from shijhon.delivery.plays import (
    _BULK_LEASE,
    _BULK_REUSE,
    _FINAL,
    _KEEPS,
    _LIBRARY_ACQUISITION,
    _RACING,
    CUT_SECONDS,
    DASH_KEPT,
    FINAL,
    FRAMED,
    HEAD_BYTES,
    MAX_MISSES,
    PLAYLIST,
    RELINKED,
    SNIFFED,
    SOURCE,
    SOURCE_HEAD,
    SOURCE_RAW,
    Known,
    Opened,
    Pin,
    Track,
    _a_manifest,
    _holds,
    _left_out,
    _sniffed,
    _undecided,
    _wire,
    known_of,
    log,
)
from shijhon.delivery.ranges import (
    _TYPES,
    ByteRange,
    _content_type,
    _probed,
    _range_headers,
    _slice,
    _starts_at_zero,
    _total,
)
from shijhon.delivery.signals import (
    _Changed,
    _Cooling,
    _Error,
    _Failed,
    _Limited,
    _Other,
    _Paced,
    _Reacquire,
    _SignIn,
    _TimedOut,
    _Wrong,
)


async def _nothing() -> None:
    return None


WRONG_SECONDS = 7 * 86400.0  # a source that delivered another recording is not asked for it
PLAYLIST_ASKS = 12  # requests for a link's first bytes, at most (#EXTM3U a byte at a time)


class Answering(Joining):
    def _probed(self, pin: Pin, requested: ByteRange | None, head: bool) -> ByteRange | None:
        """The range to ask the source for: a short one at byte zero on a link whose length
        is not read yet becomes its first ``PROBE_BYTES`` (then cut back to the client's) -
        while the length check is on."""
        if (
            self.settings.length_tolerance_seconds <= 0
            and self.settings.length_tolerance_percent <= 0
        ):
            return requested
        return _probed(pin, requested, head)

    async def _verify(
        self,
        pin: Pin,
        opened: Opened,
        track: Track,
        requested: ByteRange | None,
        deadline: float,
        cap: float | None = None,
    ) -> Opened:
        """The audio's length, read from its first bytes once per link, against the
        catalog's: another recording - an add-on's lookup handed over a remix
        album's extended version - is not used; the source is not asked for this recording
        again for a while (``_Wrong``). A format or range that does not tell passes. The
        first bytes are waited for until ``deadline`` (at least a moment): a source that
        answers and then stalls is timed out."""
        opened.length, opened.kind, opened.kbps = pin.length, pin.kind, pin.kbps
        if pin.wrong is not None:  # read and rejected already (by a request at once)
            await _closed(opened)
            raise _Wrong(pin.wrong)
        if (
            pin.checked
            or opened.body is None
            or opened.status not in (200, 206)
            or not (requested is None or requested.start == 0)
        ):
            return opened
        wait = max(1.0, deadline - self.clock())  # a moment at least, within the wait cap
        if cap is not None:
            wait = max(0.1, min(wait, cap - self.clock()))
        try:
            with anyio.fail_after(wait):
                size = pin.size
                if opened.peek is not None:
                    # (In final form: the add-on's own first bytes, as it sent them - no
                    # tag Shijhon wrote decides on its audio. Past a large tag of the
                    # file's own: what the plan read of the audio's start, and the size
                    # to read that against.)
                    head, ended, beside = await opened.peek(complete, PEEK_BYTES)
                    size = pin.size if beside is None else beside
                elif opened.final is not None and not pin.info.joined:
                    return opened  # (its first bytes did not come by this answer)
                else:
                    head, opened.body, ended = await peek(opened.body)
        except (TimeoutError, httpx.TimeoutException):  # slow, not failing
            await _closed(opened)
            # (After a wait at the add-on's limits that left it too little time: not its.)
            late = _Paced(pacing.REQUESTS) if opened.waited >= CUT_SECONDS else None
            failure = late or _TimedOut("timeout before the first bytes")
            failure.waited = opened.waited
            raise failure from None
        except httpx.HTTPError as exc:  # its audio broke off at once
            await _closed(opened)
            raise _Error(type(exc).__name__) from None
        except Exception as exc:  # a broken stream (closed, consumed): the next source
            await _closed(opened)
            raise _Failed(type(exc).__name__) from None
        except BaseException:  # canceled (a switch, the wait cap)
            await _closed(opened)
            raise
        if pin.wrong is not None:  # rejected by a request at once while this one read
            await _closed(opened)
            raise _Wrong(pin.wrong)
        if not complete(head):
            if ended:  # a short range or file: nothing to decide on; a later request does
                return opened
            pin.checked = True  # past what is read (a large tag): no length
            return opened
        pin.checked = True
        pin.length = opened.length = pin.told or audio_length(head, size)
        found = audio_kind(head, size, pin.length)
        if found is not None:
            pin.kind, pin.kbps = opened.kind, opened.kbps = found
            told = _TYPES.get(found[0])
            if told is not None and not (pin.content_type or "").startswith("audio/"):
                # The add-on named no audio type, nor did its link: the type its first
                # bytes tell, for this answer and the link's next ones.
                pin.content_type = told
                opened.headers = [
                    (k, told.encode() if k == b"content-type" else v) for k, v in opened.headers
                ]
            known = self._known.get(pin.song_id)
            if (
                not _LIBRARY_ACQUISITION.get()
                and known is not None
                and (known.source_id, known.size) == (pin.source.id, pin.size)
            ):
                self._known[pin.song_id] = replace(
                    known, kind=pin.kind, kbps=pin.kbps, content_type=pin.content_type
                )
        settings = self.settings
        wanted = track.duration_ms / 1000
        tolerance = max(
            settings.length_tolerance_seconds, settings.length_tolerance_percent / 100 * wanted
        )
        if pin.length is None or tolerance <= 0 or wanted <= 0:
            return opened
        if abs(pin.length - wanted) <= tolerance:
            return opened
        pin.wrong = f"another recording ({pin.length:.1f}s, the catalog's {wanted:.1f}s)"
        await _closed(opened)
        if not _left_out() and not _LIBRARY_ACQUISITION.get():
            self._known.pop(pin.song_id, None)  # not the song's representation
        self.registry.failed(pin.source, pin.wrong)  # once for the link
        key = _wrong_key(pin.source, track)
        self._wrong.pop(key, None)  # newest last: the oldest go first
        self._wrong[key] = self.clock() + WRONG_SECONDS
        while len(self._wrong) > MAX_MISSES:
            self._wrong.pop(next(iter(self._wrong)))
        log.info(
            "%s delivered another recording of %r: %.1fs long, the catalog's %.1fs;"
            " not asked for it again for %g days",
            pin.source.name,
            track.title,
            pin.length,
            wanted,
            WRONG_SECONDS / 86400,
        )
        raise _Wrong(pin.wrong)

    async def _request(
        self,
        pin: Pin,
        requested: ByteRange | None,
        head: bool,
        deadline: float,
        expect: Known | None = None,
        *,
        mine: bool = True,
    ) -> Opened:
        """The link's answer by its first byte (``deadline``); the caller counts its audio
        as the source's success once it is checked (``_delivered``). ``expect``: the file a
        continuing play started with - another file is ``_Changed`` for a link this request
        found (``mine``), else ``_Other`` (the link is left alone).

        The request is one of the add-on's audio openings at once (the song being
        played is not held back by them) until its first bytes of audio are there, or it
        ends without any. What the attempt waited at the add-on's limits - for this, and
        for the link when this request found it - is noted with the answer
        (``Opened.waited``) or the exception: a time that ran out after such a wait is
        ``_Paced``, not the add-on's timeout."""
        with pacing.watched() as waits:
            before = pin.waited if mine else 0.0
            try:
                opened = await self._requested(pin, requested, head, deadline, expect, mine, waits)
            except (_Failed, _Changed) as exc:
                exc.waited = before + waits.seconds
                raise
        opened.waited = before + waits.seconds
        return opened

    async def _requested(
        self,
        pin: Pin,
        requested: ByteRange | None,
        head: bool,
        deadline: float,
        expect: Known | None,
        mine: bool,
        waits: pacing.Waits,
    ) -> Opened:
        capacity = _BULK_LEASE.get()
        if (
            _BULK_REUSE.get()
            or (capacity is not None and (not capacity.active or capacity.owner is not None))
        ) and not pin.info.joined:
            raise _Reacquire("a direct transfer needs its own upstream admission", resolve=True)
        headers = dict(pin.info.headers)
        headers["accept-encoding"] = "identity"
        own_tag = pin.etag  # (another request may identify the link while this one waits)
        matching = own_tag or (expect.etag if expect is not None else None)
        if matching:
            headers["if-match"] = matching
        http = pin.source.http
        pace = pin.source.pace
        before = pin.waited if mine else 0.0
        ended: Callable[[], None] | None = None  # its audio opening at the add-on is over
        kept = False  # ... once its answer's first bytes come (told by its body)

        async def hop(url: httpx.URL) -> None:
            """Before each hop of a redirected audio request: not while the add-on's audio
            is left alone after a rate limit (another request's answer meanwhile)."""
            if pace is not None and (left := pace.audio_blocked) > 0:
                raise pacing.Blocked(left)

        try:
            try:
                with anyio.fail_after(max(0.1, deadline - self.clock())):
                    # The final form the answer is in (None: the add-on's file as it is):
                    # decided here, before anything is waited for.
                    form = self._form(pin, expect)
                    if pin.info.joined:
                        response = await self._joined(
                            pin, requested, head, deadline, matching, form, expect
                        )
                    else:
                        answered: httpx.Response | None = None
                        if form is not None:
                            answered, ended = await self._formed(
                                pin, requested, head, headers, hop, expect, form
                            )
                        if answered is None and pin.listed:
                            # Its first bytes, read for its final form, told: an HLS
                            # playlist - joined, nothing more asked of it as a file.
                            pin.info = replace(pin.info, transport="hls")
                            response = await self._joined(
                                pin, requested, head, deadline, matching, form, expect
                            )
                        else:
                            if answered is None:
                                if requested is not None:
                                    headers["range"] = requested.header()
                                elif head:
                                    headers["range"] = "bytes=0-0"
                                request = http.build_request(
                                    "GET", pin.info.url, headers=_wire(headers)
                                )
                                if pace is not None:
                                    ended = await pace.open()
                                answered = await pacing.send(
                                    http, request, turn=hop, private=tuple(pin.info.headers)
                                )
                                if pin.listed is None:  # (known: not read again)
                                    answered = await _sniffed(answered)
                            response = answered
                            if (told := response.extensions.get(PLAYLIST)) is not None:
                                pin.listed = told
                            elif pin.listed is None and _undecided(response):
                                # A cold HEAD, short range or seek of a link that does not say
                                # what it is: its first bytes tell, once for the link.
                                said = await self._playlist_start(pin, deadline)
                                if said is None:
                                    # Not told: nothing of this answer is sent - its size may be
                                    # a playlist's - and the next source is asked.
                                    await response.aclose()
                                    raise _Error("its first bytes could not be read")
                                pin.listed = said
                            if pin.listed and not _a_manifest(response):
                                response.extensions[PLAYLIST] = True
                            if manifest := _a_manifest(response):
                                # A plain link that answers with a DASH manifest or an HLS
                                # playlist: joined as one.
                                await response.aclose()
                                if ended is not None:
                                    ended()
                                    ended = None
                                pin.info = replace(pin.info, transport=manifest)
                                response = await self._joined(
                                    pin, requested, head, deadline, matching, form, expect
                                )
            except pacing.Blocked:  # left alone after a rate limit: nothing is sent
                raise _Cooling(pacing.BLOCKED) from None
            except formed.Changed as exc:
                # (An answer for the request is of another file than its first one was.)
                raise (_Changed if mine else _Other)(str(exc)) from None
            except TimeoutError:
                if pin.info.joined:
                    raise self._join_timed_out(pin, waits, before) from None
                raise self._timed_out("timeout before the first byte", waits, before) from None
            except httpx.ConnectTimeout as exc:  # no connection: an error
                raise _Error(type(exc).__name__) from None
            except httpx.TimeoutException as exc:  # slow, not failing
                raise self._timed_out(type(exc).__name__, waits, before) from None
            except httpx.HTTPError as exc:
                if denied(exc):
                    raise _Failed("audio URL not allowed by the network policy") from None
                raise _Error(type(exc).__name__) from None
            except (RuntimeError, ValueError) as exc:  # closed client, malformed URL or header
                raise _Failed(type(exc).__name__) from None
            try:
                signed_out = None
                if response.status_code == 503:
                    # (Its body, small, read within the request's time: else a plain 503.)
                    with anyio.move_on_after(max(0.1, deadline - self.clock())):
                        signed_out = await sign_in_needed(response)
                if signed_out is not None:
                    self._needs_sign_in(pin.source, signed_out.url)
                    raise _SignIn(NEEDS_SIGN_IN)
                if response.status_code == 412 and expect is not None and not mine and not own_tag:
                    # The play's own ETag was asked for: that link's file is another one.
                    raise _Other("another file (HTTP 412)")
                opened = self._answer(pin, requested, head, response, expect, mine)
                opened.peek = response.extensions.get(SOURCE_HEAD)
                opened.raw = response.extensions.get(SOURCE_RAW)
                opened.relinked = response.extensions.get(RELINKED)
                if expect is not None:
                    await self._held_to(pin, expect, opened, deadline, mine)
                opened.pin = pin
                opened.remux = pin.remux if pin.info.joined else None
                file = response.extensions.get(DASH_KEPT)
                if file is not None and opened.body is not None and self._keeps():
                    assert self.retention is not None
                    opened.capture = self.retention.dash(file, self.dash)
            except BaseException:
                with anyio.CancelScope(shield=True):
                    await response.aclose()
                raise
            if opened.body is None:
                # (Closed whatever comes: an answer received is not lost to a request
                # leaving another's link - ``_Left`` - or giving up.)
                with anyio.CancelScope(shield=True):
                    await response.aclose()
            elif ended is not None:
                # The opening lasts until the audio's first bytes (an answer's headers may
                # come long before them), or until the answer is closed unread.
                opened.body = _begun(opened.body, ended)
                opened.close = _closing(opened.close, ended)
                kept = True
            urgency = pacing.current()
            if (
                self.bulk is not None
                and _BULK_LEASE.get() is None
                and (urgency is None or urgency.level <= pacing.PLAY)
                and opened.body is not None
                and not pin.info.joined
            ):
                finished = self.bulk.observe_playback(pin.source)
                opened.body = _finishing(opened.body, finished)
                opened.close = _closing(opened.close, finished)
            return opened
        finally:
            if ended is not None and not kept:
                ended()

    async def _held_to(
        self, pin: Pin, expect: Known, opened: Opened, deadline: float, mine: bool
    ) -> None:
        """A continuing play's answer by a link: of its own file, or ``_Changed`` (``_Other``
        for another request's link). Without a strong ETag of the play's file (whatever the
        new link sends), a new link is the play's file only when its first bytes are the
        play's - one small request per link; with none known, it cannot be told and is not
        taken. Once shown, the link is what the song is known by, its first bytes the
        play's."""
        if (
            not expect.etag
            and not pin.info.joined
            and pin.info.url != expect.link
            and opened.body is not None
        ):
            if not expect.head:
                why = "another file, as far as can be told (the play's first bytes are not known)"
                raise _Changed(why) if mine else _Other(why)
            if pin.start_read is None:
                pin.start_read = await self._read_start(pin, deadline)
            if pin.start_read is None or pin.start_read[: len(expect.head)] != expect.head:
                why = "another file (its first bytes differ)"
                raise _Changed(why) if mine else _Other(why)
        if pin.head is None:
            pin.head = expect.head  # (the same file: its first bytes are the play's)
        if not _RACING.get() and (pin.watchers is None or pin.won):
            known = known_of(pin)
            if expect.final is not None or expect.plain:  # (in the form the play is in)
                known = replace(known, final=expect.final, plain=expect.plain)
            self._learned(pin.song_id, known)

    async def _playlist_start(self, pin: Pin, deadline: float) -> bool | None:
        """Whether the link's file is an HLS playlist, by its first bytes (``hls.verdict``):
        asked for as a range of a few bytes and read only until they tell - from where the
        last answer ended when an origin that caps its ranges sent fewer, and again after
        an HTTP 5xx or a broken connection, a few times at most. None: they did not tell
        (no answer of them in time, another error)."""
        head = b""
        headers = dict(pin.info.headers)
        headers["accept-encoding"] = "identity"
        http, pace = pin.source.http, pin.source.pace

        async def hop(url: httpx.URL) -> None:
            if pace is not None and (left := pace.audio_blocked) > 0:
                raise pacing.Blocked(left)

        try:
            with anyio.fail_after(max(0.1, deadline - self.clock())):
                for _ in range(PLAYLIST_ASKS):
                    at = len(head)
                    headers["range"] = f"bytes={at}-{SNIFFED - 1}"
                    request = http.build_request("GET", pin.info.url, headers=headers)
                    try:
                        response = await pacing.send(
                            http, request, turn=hop, private=tuple(pin.info.headers)
                        )
                    except httpx.TransportError as exc:
                        if denied(exc):
                            return None
                        continue  # (a broken connection: asked again)
                    try:
                        told = response.headers.get("content-range", "")
                        if response.status_code >= 500:
                            continue  # (asked again)
                        if response.status_code == 200:
                            head = b""  # (the whole file, from its start)
                        elif response.status_code != 206 or not told.startswith(f"bytes {at}-"):
                            return None
                        before = len(head)
                        async for chunk in response.aiter_bytes():
                            head += chunk
                            said = hls.verdict(head)
                            if said is not None:
                                return said
                            if len(head) >= SNIFFED:
                                break
                    finally:
                        await response.aclose()
                    if len(head) == before or len(head) >= SNIFFED:
                        return hls.verdict(head)  # (the file ends there)
        except Exception as exc:
            log.info("the first bytes of a link were not read: %s", type(exc).__name__)
        return None

    async def _read_start(self, pin: Pin, deadline: float) -> bytes | None:
        """The link's file's first ``HEAD_BYTES`` (fewer: a shorter file), by one ranged
        request; None when they could not be read (an error, no answer in time)."""
        headers = dict(pin.info.headers)
        headers["accept-encoding"] = "identity"
        headers["range"] = f"bytes=0-{HEAD_BYTES - 1}"
        data = b""
        try:
            with anyio.fail_after(max(0.1, deadline - self.clock())):
                http = pin.source.http
                request = http.build_request("GET", pin.info.url, headers=headers)
                pace = pin.source.pace

                async def hop(url: httpx.URL) -> None:
                    if pace is not None and (left := pace.audio_blocked) > 0:
                        raise pacing.Blocked(left)

                response = await pacing.send(
                    http, request, turn=hop, private=tuple(pin.info.headers)
                )
                try:
                    if response.status_code not in (200, 206):
                        return None
                    async for chunk in response.aiter_bytes():  # (identity, as they came)
                        data += chunk
                        if len(data) >= HEAD_BYTES:
                            break
                finally:
                    await response.aclose()
        except Exception as exc:
            log.info("the first bytes of a new link were not read: %s", type(exc).__name__)
            return None
        return data[:HEAD_BYTES]

    def _delivered(self, pin: Pin, opened: Opened, asked: float) -> None:
        """Its audio answered: the source's success (once per link); a delivery ends its run
        of timeouts and of errors (``SourceRegistry.succeeded``)."""
        if opened.status in (200, 206) and not pin.delivered:
            pin.delivered = True
            self.registry.succeeded(pin.source, self.clock() - asked)

    def _answer(
        self,
        pin: Pin,
        requested: ByteRange | None,
        head: bool,
        response: httpx.Response,
        expect: Known | None = None,
        mine: bool = True,
    ) -> Opened:
        """Turn the source's response into the client's; the caller closes ``response``
        when the result has no body."""
        status = response.status_code
        # An answer in final form (a direct link's, a joined DASH file's) is in the
        # output's coordinates; the add-on's file it is made of is told beside it.
        final: Final | None = response.extensions.get(FINAL)
        source: tuple[int | None, str | None] | None = response.extensions.get(SOURCE)
        if status in (403, 410, 412):
            raise _Changed(f"HTTP {status}", status)
        if status == 429:
            named = pacing.retry_after(response.headers.get("retry-after"))
            self._rate_limited(pin.source, named, audio=True)
            raise _Limited("rate limited")
        if status == 416:
            # (With the tag of the file it is of, as far as it is known: the request's
            # conditions are evaluated against that file before its range - a range that
            # cannot be met is told so only when they let it get that far.)
            if (
                expect is not None
                and final is not None
                and _FINAL.get() is not None
                and (expect.plain or (expect.final is not None and not expect.final.same(final)))
            ):
                # (The size it is told by is another file's than the play's.)
                why = "another form of the file than the play's"
                raise _Changed(why) if mine else _Other(why)
            size = _total(response) if final is not None else pin.size or _total(response)
            out = [(b"content-range", f"bytes */{size}".encode())] if size else []
            its_tag = final.etag if final is not None else pin.etag
            if its_tag:
                out.append((b"etag", conditions.wire(its_tag)))
            return Opened(
                416, [*out, (b"content-length", b"0")], None, _nothing, pin.source.name,
                final=final,
            )  # fmt: skip
        if status not in (200, 206):
            raise (_Error if status >= 500 else _Failed)(f"HTTP {status}")
        if status == 206 and not response.headers.get("content-range"):
            raise _Error("partial response without Content-Range")  # a broken answer

        sent = _total(response)  # the size of what the client is sent
        if source is not None:
            total, etag = source
        else:
            total, etag = sent, conditions.response_tag(response.headers)
        if expect is not None:
            # Only the file the continuing play started with will do - whatever another
            # request has learned of the link while this one waited for its answer.
            if not mine and not _holds(pin, expect):
                raise _Other("another file")  # known as one by now: that link is left alone
            sized = expect.size is None or total is None or total == expect.size
            tagged = not expect.etag or not etag or etag == expect.etag
            if not (sized and tagged):
                if mine:
                    raise _Changed("size changed" if not sized else "representation changed")
                if pin.size is None:
                    pin.size, pin.etag = total, etag  # what that link serves
                raise _Other("another file")
            if (
                _FINAL.get() is not None
                and (expect.final is not None or expect.plain)
                and (final is None) != (expect.final is None)
            ) or (
                _FINAL.get() is not None
                and expect.final is not None
                and not expect.final.same(final)
            ):
                # (The same file at the add-on, in another form than the play's: other
                # bytes at its offsets.)
                why = "another form of the file than the play's"
                raise _Changed(why) if mine else _Other(why)
        if pin.size is None:
            if pin.etag and etag and etag != pin.etag:  # it ignored If-Match
                raise _Changed("representation changed")
            pin.size, pin.etag = total, etag or pin.etag
        elif total is not None and total != pin.size:
            raise _Changed("size changed")
        elif pin.etag and etag and etag != pin.etag:
            raise _Changed("representation changed")
        if final is not None and pin.etag is None and etag and not pin.info.joined:
            # (The link's file has a strong tag after all - every answer this one was
            # made of said so itself: its next requests are asked by it.)
            pin.etag = etag
        if expect is not None:
            # The play's file: what the play knows of it stays known where this answer does
            # not tell (no size, no ETag; a later range tells no format) - its next ranges
            # are held to it.
            pin.size = expect.size if pin.size is None else pin.size
            pin.etag = pin.etag or expect.etag
            if pin.kind is None:
                pin.kind, pin.kbps = expect.kind, expect.kbps
        if pin.content_type is None:
            told = _content_type(response.headers.get("content-type"), pin.info)
            if not told.startswith("audio/"):
                # (A new link to the play's file that names no audio type: the type its
                # file was found to have - by the play, or by what its bytes told.)
                found = expect.content_type if expect is not None else None
                if found is not None and found.startswith("audio/"):
                    told = found
                elif pin.kind is not None and pin.kind in _TYPES:
                    told = _TYPES[pin.kind]
            pin.content_type = told
        # A racer's file is the play's only once it has won - so is that of a link a race
        # published before its audio, for another request on it (``watchers``): the race
        # notes its winner's.
        if expect is None and not _RACING.get() and (pin.watchers is None or pin.won):
            # (A continuing play's new link is the song's file only once it is shown to be
            # the play's: ``_requested``.)
            known = known_of(pin)
            if _FINAL.get() is not None:  # (a client's: in the form this answer is in)
                known = replace(known, final=final, plain=final is None)
            self._learned(pin.song_id, known)
        content_type = pin.content_type or "application/octet-stream"
        common = [(b"content-type", content_type.encode()), (b"accept-ranges", b"bytes")]
        # (Never the add-on's own tag for a file in another form: it names other bytes.)
        tag = final.etag if final is not None else pin.etag
        if tag:
            common.append((b"etag", conditions.wire(tag)))
        encoding = response.headers.get("content-encoding")
        if encoding and encoding != "identity":
            common.append((b"content-encoding", encoding.encode()))
        total = sent  # (from here on: the answer's own size, as the client is told it)

        if head:
            if requested is None or total is None:
                length = [(b"content-length", str(total).encode())] if total is not None else []
                return Opened(200, common + length, None, _nothing, pin.source.name, final=final)
            span = requested.resolve(total)
            if span is None:
                past = [(b"content-range", f"bytes */{total}".encode())]
                return Opened(
                    416, past + ([(b"etag", conditions.wire(tag))] if tag else []), None, _nothing
                )
            return Opened(
                206, common + _range_headers(*span, total), None, _nothing, pin.source.name,
                final=final,
            )  # fmt: skip

        capture = None
        if (
            self.retention is not None
            and self._keeps()
            and not pin.info.joined
            and (not encoding or encoding == "identity")
        ):
            if final is not None:  # (held, and kept, as it is sent: in its final form)
                capture = self.retention.formed(
                    pin, final, response, bool(response.extensions.get(FRAMED))
                )
            else:
                capture = self.retention.capture(pin, response, total, etag)
        raw = response.aiter_raw() if capture is None else capture.tap(response.aiter_raw())
        if final is None and pin.head is None and _starts_at_zero(response):
            raw = self._collecting(raw, pin, total)  # (its first bytes, as they come)

        if status == 206:
            out = [
                *common,
                (b"content-range", response.headers["content-range"].encode()),
                (b"content-length", response.headers.get("content-length", "").encode()),
            ]
            out = [(k, v) for k, v in out if v]
            return Opened(
                206, out, raw, response.aclose, pin.source.name, capture=capture, final=final
            )

        # 200: the whole representation.
        if requested is not None and total is not None:
            span = requested.resolve(total)
            if span is None:
                past = [(b"content-range", f"bytes */{total}".encode())]
                return Opened(
                    416, past + ([(b"etag", conditions.wire(tag))] if tag else []), None, _nothing
                )
            first, last = span
            body = _slice(raw, first, last)
            return Opened(
                206,
                common + _range_headers(first, last, total),
                body,
                response.aclose,
                pin.source.name,
                capture=capture,
                final=final,
            )
        length = [(b"content-length", str(total).encode())] if total is not None else []
        return Opened(
            200, common + length, raw, response.aclose, pin.source.name, capture=capture,
            final=final,
        )  # fmt: skip

    async def _collecting(
        self, chunks: AsyncIterator[bytes], pin: Pin, total: int | None
    ) -> AsyncIterator[bytes]:
        """``chunks`` from the file's start, its first ``HEAD_BYTES`` noted on the link (and
        on what the song is known by, while it is that link's file) as they pass."""
        wanted = HEAD_BYTES if total is None else min(HEAD_BYTES, total)
        head = bytearray()
        ended = False
        try:
            async for chunk in chunks:
                if pin.head is None and len(head) < wanted:
                    head += chunk[: wanted - len(head)]
                    if len(head) >= wanted:
                        self._noted_head(pin, bytes(head))
                yield chunk
            ended = True
        finally:
            if ended and pin.head is None and head and total is None:
                self._noted_head(pin, bytes(head))  # (a file shorter than that)

    def _keeps(self) -> bool:
        """Whether the audio being opened may go to a client and be held once it has
        (``retention``): read on into its file, its later ranges served from it - and put in
        the library when songs are kept."""
        return self.retention is not None and _KEEPS.get()


async def _begun(chunks: AsyncIterator[bytes], begun: Callable[[], None]) -> AsyncIterator[bytes]:
    """``chunks``, telling ``begun`` at the first of them - or at their end, when none
    came."""
    try:
        async for chunk in chunks:
            begun()
            yield chunk
    finally:
        begun()


def _closing(close: Callable[[], Awaitable[None]], ended: Callable[[], None]) -> Any:
    """``close``, telling ``ended`` once it is done (an answer closed unread)."""

    async def closed() -> None:
        try:
            await close()
        finally:
            ended()

    return closed


async def _finishing(body: AsyncIterator[bytes], ended: Callable[[], None]) -> AsyncIterator[bytes]:
    try:
        async for chunk in body:
            yield chunk
    finally:
        ended()


async def _closed(opened: Opened) -> None:
    with anyio.CancelScope(shield=True):
        await opened.close()

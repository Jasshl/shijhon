"""DASH links and HLS playlists (``delivery/dash.py``): joined into one file first, or -
DASH only - streamed at once as the song's library file, assembled while its segments
arrive (``delivery/native.py``), or as one MP4 file of the segments where it cannot be.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any

import anyio
import httpx

from shijhon.delivery import finalform, formed, pacing
from shijhon.delivery.addon import NEEDS_SIGN_IN
from shijhon.delivery.dash import CapacityLease, DashError, Joined, Link, Stream, link_key
from shijhon.delivery.formed import Final
from shijhon.delivery.forming import TAGS_GRACE, TAGS_SECONDS, Forming
from shijhon.delivery.plays import (
    _BULK_LEASE,
    _BULK_REUSE,
    _TAGS_FROM,
    _WAITED,
    DASH_KEPT,
    FINAL,
    SOURCE,
    Known,
    Pin,
    log,
)
from shijhon.delivery.ranges import ByteRange
from shijhon.delivery.signals import (
    _Changed,
    _Cooling,
    _Error,
    _Failed,
    _Joining,
    _Limited,
    _Paced,
    _paced,
    _Reacquire,
    _SignIn,
    _TimedOut,
    _Unusable,
)


class Joining(Forming):
    def _let_go(self, pin: Pin) -> None:
        """A stopped attempt's link: a DASH join it began stops, unless another request
        waits for it."""
        if self.dash is not None and pin.info.joined:
            self.dash.let_go(self._dash_key(pin))

    def _join_timed_out(self, pin: Pin, waits: pacing.Waits, before: float) -> _TimedOut:
        """A DASH link's attempt whose time ran out: a timeout as ``_timed_out`` says - and
        when its join goes on, one that keeps the link for a client's retry (``_Joining``)."""
        timed_out = self._timed_out("timeout while joining the segments", waits, before)
        if _paced(timed_out) or self.dash is None:
            return timed_out
        state = self.dash.outlasts(self._dash_key(pin))
        if state is None:
            return timed_out
        said = "joined a moment later" if state == "kept" else "the join goes on"
        return _Joining(f"timeout while joining the segments ({said})", again=state == "again")

    def _dash_key(self, pin: Pin) -> str:
        """The key of the pin's add-on track in the quality range chosen (``link_key``)."""
        addon = pin.source.addon
        quality = self._dash_quality(pin)
        return link_key(str(addon.base), addon.settings, pin.track_id, quality)

    def _dash_quality(self, pin: Pin) -> tuple[str, str]:
        return (
            ("any", "lossless")
            if pin.cached
            else (self.settings.dash_quality_from, self.settings.dash_quality_to)
        )

    def _continuing_dash(self, pin: Pin, capacity: CapacityLease) -> bool:
        dash = self.dash
        if dash is None:
            return False
        key = self._dash_key(pin)
        return dash.continuing(key, self._dash_start(pin, key, pin.etag), capacity)

    def _dash_start(self, pin: Pin, key: str, matching: str | None) -> str:
        """How the link's file is served: as the play's own file was, else as
        ``dash_start`` says - an HLS playlist's always joined first (its segments are no
        MP4 file to serve at once)."""
        assert self.dash is not None
        held = self.dash.holding(key, matching) if matching else None
        if held is not None:
            return held
        return "complete" if pin.info.transport == "hls" else self.settings.dash_start

    async def _joined(
        self,
        pin: Pin,
        requested: ByteRange | None,
        head: bool,
        deadline: float,
        matching: str | None,
        form: formed.Form | None = None,
        expect: Known | None = None,
    ) -> httpx.Response:
        if self.bulk is None or _BULK_LEASE.get() is not None:
            return await self._joined_from(pin, requested, head, deadline, matching, form, expect)
        while True:
            lease = self.bulk.playback_lease(pin.source)
            token = _BULK_LEASE.set(lease)
            try:
                return await self._joined_from(
                    pin, requested, head, deadline, matching, form, expect
                )
            except _Reacquire:
                # Playback admission is immediate. A whole-file fallback or a live
                # selection change gets a new lease rather than recycling a job's.
                pass
            finally:
                _BULK_LEASE.reset(token)
                lease.close()

    async def _joined_from(
        self,
        pin: Pin,
        requested: ByteRange | None,
        head: bool,
        deadline: float,
        matching: str | None,
        form: formed.Form | None = None,
        expect: Known | None = None,
    ) -> httpx.Response:
        """A DASH link's answer, as a ranged source's would be: its file served at once
        (``dash_start``), or its joined file (kept, or joined now by ``deadline``); the
        range asked for (416 past its end; a HEAD's one byte), with its size, type and
        strong ETag - 412 when ``matching`` is another. A play goes on with the kind of
        file it started with. A join this starts goes on for up to the client's wait cap,
        whatever this request's time - for a request someone waits on, for that long after
        its own time (the app's retry joins it).

        ``form``: a joined file is answered in final form (``delivery/finalform.py``) -
        the placeholder's tags and the reserve are written into it once, when it is
        joined, before its size and tag are told (``Dash.joined``), so that what is sent
        is what is kept. Its size and tag are that file's own (``FINAL``), and a play that
        goes on is held to them; the link itself is held to no file then (``SOURCE``: a
        fetch for the library may be answered with the same file, or with another). A
        file served at once is a native file with them written in (``delivery.native``),
        made while its segments arrive, and named so in the same way - or, for audio a
        native file is not written of, today's MP4 of the segments, as before."""
        dash = self.dash
        off = self.joined_off(pin.info.transport)
        if off is not None or dash is None:  # (a plain link that answered with a manifest)
            raise _Failed(f"{pin.info.transport.upper()} is off ({off})")
        settings = self.settings
        quality = self._dash_quality(pin)
        capacity = _BULK_LEASE.get()
        link = Link(
            self._dash_key(pin),
            pin.info.url,
            pin.info.headers,
            pin.source.http,
            pin.source.pace,
            pin.source.name,
            capacity,
            _BULK_REUSE.get()
            or (capacity is not None and (not capacity.active or capacity.owner is not None)),
            signed_out=partial(self._needs_sign_in, pin.source),
        )
        wanted = pin.seconds
        tolerance = max(
            settings.length_tolerance_seconds, settings.length_tolerance_percent / 100 * wanted
        )
        lasting = settings.max_wait_seconds
        if _WAITED.get():  # (its time is the client's wait: the retry's comes after it)
            lasting += max(0.0, deadline - self.clock())
        if form is not None:
            # (In final form: the play's own file by its tag, whatever the link's is.)
            matching = expect.final.etag if expect is not None and expect.final else None
        # (A request whose audio goes to no listener - a download-first fetch, a fetch for
        # the library, which writes its own tags - may take a file kept with any; a
        # listener's request without tags gets the file without them.)
        start = self._dash_start(pin, link.key, matching)
        if start == "at_once":
            starting = not head and (requested is None or requested.start == 0)
            # (The time the tags are waited for runs from the client's request, through its
            # link's resolution and the planning: only what is left of it is waited for once
            # the representation is planned.)
            began = _TAGS_FROM.get()
            began = anyio.current_time() if began is None else began
            tags_until = began + (TAGS_GRACE if starting else TAGS_SECONDS)
            try:
                stream = await dash.served(
                    link,
                    quality=quality,
                    at_once=settings.dash_segments_at_once,
                    seconds=wanted,
                    tolerance=tolerance,
                    deadline=deadline,
                    lasting=lasting,
                    limited=lambda named: self._rate_limited(pin.source, named, audio=True),
                    wanted=partial(self._wanted, form, tags_until),
                    not_size=partial(self._silent, form) if form is not None else None,
                    matching=matching,
                    any_file=not _WAITED.get(),
                )
            except DashError as exc:
                if exc.kind != "whole":
                    raise self._dash_failed(pin, exc) from None
            else:
                return await self._streamed(pin, stream, requested, head, matching, form, expect)
        pin.remux = pin.told = None
        joining = partial(
            dash.joined,
            link,
            quality=quality,
            at_once=settings.dash_segments_at_once,
            seconds=wanted,
            tolerance=tolerance,
            deadline=deadline,
            lasting=lasting,
            limited=lambda named: self._rate_limited(pin.source, named, audio=True),
        )
        if form is not None and form.coming is not None:
            # A catalog song played before its commit, its tags still being computed: the
            # file is joined at once, without them, while they are waited for - for as
            # long as the join takes, or the time tags are waited for when it takes less -
            # and then written into a copy of it (``Dash.joined``'s copy with a recipe's
            # tags).
            starting = not head and (requested is None or requested.start == 0)
            # (Joined without tags meanwhile - its own plain file, of which the tagged copy
            # is made; the play keeps it when the tags do not come.)
            if not await self._tagged_beside(form, joining, starting, deadline, pin):
                form = None
        recipe = form.recipe if form is not None else None
        extensions: dict[str, Any] = {}
        try:
            joined = await dash.joined(
                link,
                quality=quality,
                at_once=settings.dash_segments_at_once,
                seconds=wanted,
                tolerance=tolerance,
                deadline=deadline,
                lasting=lasting,
                limited=lambda named: self._rate_limited(pin.source, named, audio=True),
                recipe=recipe,
                not_size=partial(self._silent, form) if form is not None else None,
                matching=matching,
                any_file=not _WAITED.get(),
            )
        except DashError as exc:
            raise self._dash_failed(pin, exc) from None
        if matching and matching != joined.etag:
            headers = {
                "content-type": joined.content_type,
                "accept-ranges": "bytes",
                "etag": joined.etag,
            }
            return httpx.Response(412, headers=headers)
        if form is not None and joined.form is not None and joined.form.tags == form.recipe.tags:
            # The file itself is in final form: named by its own size and tag.
            final = Final(
                joined.size, joined.etag, joined.etag, joined.etag, form.recipe, (None, None),
                (pin.source.id, pin.track_id), finalform.Outcome(joined.form),
            )  # fmt: skip
            extensions = {FINAL: final, SOURCE: (None, None)}
            if form.final is None:
                form.final = final
            if form is pin.form and pin.final is None:
                pin.final = final
        elif form is not None and expect is not None and expect.final is not None:
            # (The play's file in final form is not to be had again: not another one.)
            return httpx.Response(412, headers={"etag": joined.etag})
        # (From here to the reader's lease nothing waits: the file cannot go meanwhile.)
        headers = {
            "content-type": joined.content_type,
            "accept-ranges": "bytes",
            "etag": joined.etag,
        }
        first, last, status = 0, joined.size - 1, 200
        asked = requested if requested is not None else ByteRange(0, 0) if head else None
        if asked is not None:
            span = asked.resolve(joined.size)
            if span is None:
                return httpx.Response(
                    416,
                    headers={"content-range": f"bytes */{joined.size}"},
                    extensions=extensions,
                )
            (first, last), status = span, 206
            headers["content-range"] = f"bytes {first}-{last}/{joined.size}"
        headers["content-length"] = str(last - first + 1)
        return httpx.Response(
            status,
            headers=headers,
            stream=dash.body(joined, first, last),
            extensions={DASH_KEPT: joined, **extensions},
        )

    async def _wanted(
        self, form: formed.Form | None, until: float
    ) -> tuple[finalform.Recipe | None, int | None]:
        """The tags a file served at once is made with for this request (``Dash.served``,
        once its representation is planned), and a FLAC file's padding when its play began
        with one: its form's (``_form``). A catalog song's tags still being computed are
        waited for until ``until`` (anyio's clock: the time tags are waited for, from the
        request's start - ``TAGS_GRACE`` for a request from the file's start, else
        ``TAGS_SECONDS``), and
        else the link's file is served without them, decided once for the link
        (``_tagged``). None: no tags (no form, or none could be had)."""
        if form is None:
            return None, None
        if form.coming is not None and not await self._tagged(
            form, max(0.0, until - anyio.current_time())
        ):
            return None, None
        if form.untagged:
            return None, None
        return form.recipe, form.padding

    async def _streamed(
        self,
        pin: Pin,
        stream: Stream,
        requested: ByteRange | None,
        head: bool,
        matching: str | None,
        form: formed.Form | None = None,
        expect: Known | None = None,
    ) -> httpx.Response:
        """A DASH link's file served at once, as a ranged source's answer: its first media
        segment the range covers waited for (its failure is the attempt's), the rest sent
        as it comes. A native file with ``form``'s tags written in is the song's file in
        final form (``FINAL``), named by its own size and tag, as a joined one is."""
        dash = self.dash
        assert dash is not None
        file = stream.file
        headers = {"content-type": file.content_type, "accept-ranges": "bytes", "etag": file.etag}
        if matching and matching != file.etag:
            return httpx.Response(412, headers=headers)
        extensions: dict[str, Any] = {DASH_KEPT: file}
        final: Final | None = None
        if form is not None and file.form is not None and file.form.tags == form.recipe.tags:
            final = Final(
                file.size, file.etag, file.etag, file.etag, form.recipe, (None, None),
                (pin.source.id, pin.track_id), finalform.Outcome(file.form),
                padding=stream.padding,
            )  # fmt: skip
            extensions.update({FINAL: final, SOURCE: (None, None)})
        elif form is not None and expect is not None and expect.final is not None:
            # (The play's file in final form is not to be had again: not another one.)
            return httpx.Response(412, headers={"etag": file.etag})
        first, last, status = 0, file.size - 1, 200
        asked = requested if requested is not None else ByteRange(0, 0) if head else None
        if asked is not None:
            span = asked.resolve(file.size)
            if span is None:
                return httpx.Response(
                    416,
                    headers={"content-range": f"bytes */{file.size}"},
                    extensions={k: v for k, v in extensions.items() if k != DASH_KEPT},
                )
            (first, last), status = span, 206
            headers["content-range"] = f"bytes {first}-{last}/{file.size}"
        headers["content-length"] = str(last - first + 1)
        # (A native file is the library's as it is; today's MP4 is copied out of.)
        pin.remux, pin.told = (None if file.native else file.kind), stream.seconds
        body = dash.stream_body(stream, first, last)  # (its lease: the file stays meanwhile)
        covered = [index for index, _, _ in file.layout.pieces(first, last) if index >= 0]
        if covered and not head:
            try:
                await dash.ready(stream, covered[0])
            except DashError as exc:
                await body.aclose()
                raise self._dash_failed(pin, exc) from None
            except BaseException:
                await body.aclose()
                raise
        if final is not None and form is not None:  # (its answer is to be had: named so)
            if form.final is None:
                form.final = final
            if form is pin.form and pin.final is None:
                pin.final = final
        return httpx.Response(status, headers=headers, stream=body, extensions=extensions)

    async def _tagged_beside(
        self,
        form: formed.Form,
        joining: Callable[..., Awaitable[Joined]],
        starting: bool,
        deadline: float,
        pin: Pin,
    ) -> bool:
        """Whether a pending form's tags came (``_tagged``) while the link's file was joined
        without them (``joining``): waited for until the join ends, or - when it ends
        sooner - for the time tags are waited for, from the start (``TAGS_GRACE`` for a
        request from the file's start, else ``TAGS_SECONDS``). Not there by then, the link's
        file is served as it is - decided once for the link, for every request of it from
        then on (a link has one form, fixed at its first request), and the waiters told. A
        join that fails decides nothing (another request may yet decide) and is the
        request's failure, raised as itself."""
        coming = form.coming
        began = _TAGS_FROM.get()  # (from the client's request, through its link's resolution)
        began = anyio.current_time() if began is None else began
        allowance = TAGS_GRACE if starting else TAGS_SECONDS
        done = anyio.Event()
        failure: Exception | None = None

        async def tags() -> None:
            await self._tagged(form, max(allowance, deadline - self.clock()))
            done.set()

        async with anyio.create_task_group() as beside:
            beside.start_soon(tags)
            try:
                await joining(recipe=None)
            except Exception as exc:  # (raised after the group: not in an exception group)
                failure = exc
            else:
                with anyio.move_on_after(max(0.0, began + allowance - anyio.current_time())):
                    await done.wait()
                if not done.is_set() and coming is not None and form.coming is coming:
                    form.coming = None
                    form.untagged = True
                    log.info(
                        "a catalog song played before its commit is served as the add-on"
                        " sends it: its tags were not computed by the end of its join"
                    )
                    form.wake()
            beside.cancel_scope.cancel()
        if isinstance(failure, DashError):
            raise self._dash_failed(pin, failure) from None
        if failure is not None:
            raise failure
        return not form.untagged and form.coming is None

    def _dash_failed(self, pin: Pin, exc: DashError) -> Exception:
        """A join's failure as the routing's: a manifest Shijhon does not play, or a
        preview, is unusable audio (the add-on's failure in its diagnostics, once a join),
        and so is one without a quality in the range chosen (no failure of the add-on's);
        an expired link is re-resolved; a manifest or a segment that says the add-on's
        operator must sign in again is that (``_SignIn``); the others are as a direct
        link's would be."""
        if exc.kind == "capacity":
            return _Reacquire(str(exc))
        if exc.kind == "range":
            return _Unusable(str(exc))
        if exc.kind in ("unsupported", "short"):
            reason = f"unsupported {pin.info.transport.upper()}: {exc}"
            if exc.kind == "short":
                reason = f"a preview ({exc.seconds or 0:.1f}s, the catalog's {pin.seconds:.1f}s)"
            if not exc.counted:  # (one join's answer goes to each request that waited)
                exc.counted = True
                self.registry.failed(pin.source, reason)
            return _Unusable(reason)
        if exc.kind == "expired":
            return _Changed(str(exc), exc.status)
        if exc.kind == "changed":  # (the file served is not that link's any more)
            return _Changed(str(exc), 412)
        if exc.kind == "cooling":
            return _Cooling(str(exc))
        if exc.kind == "denied":
            return _Failed("audio URL not allowed by the network policy")
        if exc.kind == "error":
            return _Error(str(exc))
        if exc.kind == "timeout":
            return _TimedOut(str(exc))
        if exc.kind == "paced":
            return _Paced(str(exc))
        if exc.kind == "rate_limited":
            return _Limited(str(exc))
        if exc.kind == "sign_in":  # (no error: passed over for a while, as for a link's)
            self._needs_sign_in(pin.source, exc.url)
            return _SignIn(NEEDS_SIGN_IN)
        return _Failed(str(exc))  # another answer

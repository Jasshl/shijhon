"""Answers in final form (``delivery/finalform.py``, ``delivery/formed.py``): a request
resolved against the song's library file - the add-on's audio with the placeholder's tags
written in - and its plan of first bytes made and kept.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any

import anyio
import httpx

from shijhon.delivery import finalform, formed, hls, pacing
from shijhon.delivery.addon import StreamInfo
from shijhon.delivery.formed import Final
from shijhon.delivery.length import PEEK_BYTES
from shijhon.delivery.outcomes import Outcomes
from shijhon.delivery.plays import (
    _FINAL,
    FINAL,
    FRAMED,
    HEAD_BYTES,
    RELINKED,
    SOURCE,
    SOURCE_HEAD,
    SOURCE_RAW,
    Known,
    Pin,
    _a_manifest,
    _link,
    _sniffed,
    _wire,
    log,
)
from shijhon.delivery.ranges import ByteRange
from shijhon.delivery.signals import _Changed

# Plans kept: a song's first part each (its tags as written, an M4A's "moov"), in all at most
# so many bytes.
MAX_PLANS = 256
MAX_PLAN_BYTES = 64 * 2**20
MAX_FORMS = 4  # the tags a link's file is served with at once (plays that began with others)
# How long the answer asked for beside a file's first part (for a request that starts in
# the middle of it) may take from when it was asked for, once the plan is there and it is
# not: this long, or twice the time the plan took when that is more - then the span is
# asked for exactly (an answer that hangs does not hold the request).
SPARE_GRACE = 1.0
# The tags a catalog song played before its commit will have, computed beside its routing:
# waited for, once the add-on's first answer is there, for so long at most (a request that
# starts further on: for so long) - else its file is served as it is.
TAGS_GRACE = 0.25
TAGS_SECONDS = 1.0
# A link that answers a request for a file in final form as expired (HTTP 403, 410) is
# replaced by a new one of the add-on's for the same track, and the request made again by
# the file's strong ETag: so many times for one request to the add-on, so many in all for
# a client's request, each new link asked for within so many seconds.
RENEWALS_AT_ONCE = 2
RENEWALS = 16
RENEW_SECONDS = 10.0
_SPENT = (403, 410)


# The recipe of a form whose tags are being computed: never planned with (``_tagged``).
_PENDING = finalform.Recipe("{}")


class Forming(Outcomes):
    def _form(self, pin: Pin, expect: Known | None) -> formed.Form | None:
        """The final form the request's answer is in (``formed.Form``), or None: the
        add-on's file as it is. A link has one form for its plays: with the tags of the
        first client's request on it, decided then - tags that change meanwhile are written
        when the song is kept. A continuing play goes on in the form it began in, with the
        tags it began with, and a FLAC file with the padding it began with (on another
        link than the one it began on, the link's own form may have chosen another one).
        Never for a request that is not a client's of a placeholder (``_FINAL``): a fetch
        for the library on the same link gets the add-on's file."""
        wanted = _FINAL.get()
        if wanted is None:
            return None
        padding: int | None = None
        if expect is not None and (expect.final is not None or expect.plain):
            if expect.final is None:
                return None
            recipe, padding = expect.final.recipe, expect.final.padding
        else:
            if pin.form is None:
                if wanted[0] is not None:
                    pin.form = formed.Form(finalform.Recipe(wanted[0]))
                    self._silent_soon(pin, pin.form, wanted[1])
                elif wanted[2] is not None:
                    # A catalog song before its commit: in the form its placeholder's
                    # file will have, its tags computed beside the play (``_tagged``).
                    pin.form = formed.Form(_PENDING, coming=wanted[2])
                else:
                    return None  # (no tags to be had: an owned song, a catalog song)
            if pin.form.untagged:
                return None
            recipe = pin.form.recipe
        form: formed.Form | None = pin.form
        if form is None or not _serves(form, recipe, padding):
            key = (recipe.tags, padding)
            form = pin.forms.pop(key, None)
            if form is None:
                form = formed.Form(recipe, padding=padding)
                form.placeholder = wanted[1]  # (its own silent-size check, when kept)
            while len(pin.forms) >= MAX_FORMS:  # (the one used longest ago goes)
                pin.forms.pop(next(iter(pin.forms)))
            pin.forms[key] = form
        return form

    async def _tagged(self, form: formed.Form, wait: float) -> bool:
        """Whether the tags of a form whose tags were being computed (a catalog song played
        before its commit) are there: waited for ``wait`` seconds at most - else, or when
        they could not be had, the link's file is served as it is from then on (a play
        never changes its form)."""
        coming = form.coming
        if coming is None:
            return not form.untagged
        tags = await coming.tags(wait)
        if form.coming is coming:  # (the first request to know: for all on the link)
            form.coming = None
            if tags is None:
                form.untagged = True
                log.info(
                    "a catalog song played before its commit is served as the add-on sends it: %s",
                    coming.why or "its tags were not computed in time",
                )
            else:
                form.recipe = finalform.Recipe(tags)
            form.wake()
        return not form.untagged

    def _silent_soon(self, pin: Pin, form: formed.Form, placeholder: str | None) -> None:
        """The silent placeholder's size is read for a FLAC file's plan (``finalform``), in
        a worker thread: beside the request to the add-on when the add-on said its file
        is FLAC, else when the plan asks (``_silent``)."""
        if placeholder is None or self.silent_size is None:
            return
        form.placeholder = placeholder
        info = pin.info
        said = " ".join(filter(None, (info.format, info.container, info.codec))).lower()
        if "flac" in said and self.spawn is not None:
            self.background(partial(self._silent, form))

    async def _silent(self, form: formed.Form) -> int | None:
        """The silent placeholder's size as it is now, read in a worker thread, once for
        the form; None: not known (none, or it was not read within a moment - the swap's
        own check decides). A read that was given up tells nothing: the next one asks
        again."""
        if form.placeholder is None or self.silent_size is None:
            return None
        if form.silent is None:
            with anyio.move_on_after(1.0):
                size = await anyio.to_thread.run_sync(
                    self.silent_size, form.placeholder, abandon_on_cancel=True
                )
                form.silent = (size,)
        return form.silent[0] if form.silent is not None else None

    def _generation(self, pin: Pin, size: int | None, etag: str | None) -> tuple[Any, ...]:
        """One file of an add-on's track: its size and its strong ETag - for one track, a
        strong ETag names the same bytes whatever link gives them (the add-on protocol),
        and where a link points is no part of what the file is. Without a strong ETag
        the exact link stands in for it: two answers of the same link that tell the same
        size are one file, and nothing says that another link gives the same bytes."""
        return size, etag or f"link {pin.info.url}"

    def _plan_key(
        self, pin: Pin, generation: tuple[Any, ...], recipe: finalform.Recipe
    ) -> tuple[Any, ...]:
        """What a plan is of: one file at an add-on - its add-on and track there, and the
        file (``_generation``) - and the tags (with a FLAC file's padding, when a play
        that goes on has it chosen)."""
        return pin.source.id, pin.track_id, *generation, recipe.tags

    def _plan_kept(
        self, pin: Pin, form: formed.Form, generation: tuple[Any, ...]
    ) -> finalform.Plan | None:
        """The plan made before for this file at the add-on and these tags, if any, once
        this link's own bytes gave it (``Form.proved``): a link is renewed, and each one
        reads its file's first part once - for its plan, which must be the one there is
        (``_decided``) - before a plan made by another link's bytes maps its ranges.
        Plans are held in one place, bounded in number and size (the newest last); links
        hold none."""
        proved = form.proved.get(generation)
        if proved is None:
            return None
        key = (*self._plan_key(pin, generation, form.recipe), form.padding)
        plan = self._plans.get(key)
        if plan is None or (plan.head, plan.digest) != proved:
            return None  # (none, or another link's of other first bytes: made anew)
        self._plans.move_to_end(key)
        return plan

    async def _decided(
        self,
        pin: Pin,
        form: formed.Form,
        size: int | None,
        etag: str | None,
        make: Callable[[], Awaitable[finalform.Plan | None]],
    ) -> finalform.Plan | None:
        """The plan for one file the link gives (``size``, ``etag``: as its answers tell
        it), or None: it is served as it is. Decided once: by the request that asks first
        (``make``: its plan, from the file's first bytes as it reads them; None: found not
        to be planned), for all that ask meanwhile - they wait, and when that request
        leaves without a decision (it failed, or was given up), the next one makes it. A
        plan there is for the file by another link's request is taken once this link's
        own made the same one."""
        generation = self._generation(pin, size, etag)
        while True:
            if generation in form.plain:
                return None
            plan = self._plan_kept(pin, form, generation)
            if plan is not None:
                return plan
            waiting = form.making.get(generation)
            if waiting is not None:
                await waiting.wait()
                continue
            done = form.making[generation] = anyio.Event()
            try:
                plan = await make()
                if plan is None:
                    form.plain.add(generation)
                    if form is pin.form:
                        pin.plain = True
                else:
                    key = (*self._plan_key(pin, generation, form.recipe), form.padding)
                    known = self._plans.get(key)
                    if known is not None and _same_plan(known, plan):
                        # (The file another link's request planned, by this link's own
                        # first bytes: one plan for both - and what was made of its
                        # last part, for an index that comes last.)
                        plan = known
                    else:
                        # (None yet - or this link gives another file under the same
                        # size and tag: its own plan, which names another output.)
                        self._plans[key] = plan
                    self._plans.move_to_end(key)
                    form.proved[generation] = (plan.head, plan.digest)
                    while len(self._plans) > 1 and (
                        len(self._plans) > MAX_PLANS
                        or sum(kept.held for kept in self._plans.values()) > MAX_PLAN_BYTES
                    ):
                        self._plans.popitem(last=False)
                form.seen = (size, etag)
                return plan
            finally:
                del form.making[generation]
                done.set()
                form.wake()

    async def _planned(
        self,
        reads: formed.Reads,
        pin: Pin,
        form: formed.Form,
        size: int | None,
        etag: str | None,
    ) -> finalform.Plan | None:
        """The plan for the link's file, made from its first bytes (``reads``: read as far
        as the plan asks, no further); None: not planned - its format or layout is served
        as it is. A file planned before its size was told keeps that plan's choices once
        an answer tells it (``finalform.sized``): what was sent of it joins what is sent
        now. A play that goes on has its FLAC file's padding as it began with it
        (``Form.padding``), whatever the silent placeholder's size says now; a file that
        ends up with that size is not handed to the keep as prepared (the swap tags its
        copy as before)."""
        if size is not None:
            unsized = self._plan_kept(pin, form, self._generation(pin, None, etag))
            if unsized is not None:
                try:
                    return await self._promoted(form, finalform.sized(unsized, size))
                except finalform.Unplanned as exc:
                    log.debug("%s: served as it is (%s)", pin.source.name, exc)
                    return None
        steps = finalform.planning(size, form.recipe, form.padding)
        first: bytes | None = None  # (the file's first bytes, as the plan read them)
        try:
            need = next(steps)
            while True:
                if need == finalform.SILENT:
                    silent = await self._silent(form)
                    need = steps.send(b"" if silent is None else silent.to_bytes(8, "big"))
                elif need[0] == finalform.SKIPPED:
                    reads.note_skipped(need[1])
                    need = steps.send(b"")
                else:
                    data = await reads.need(*need)
                    if first is None and need[0] == 0:
                        first = data
                    need = steps.send(data)
        except StopIteration as done:
            plan: finalform.Plan = done.value
        except (finalform.Unplanned, formed.TooLarge) as exc:
            log.debug("%s: served as it is (%s)", pin.source.name, exc or "too large a first part")
            if first is not None and not pin.info.joined and hls.listed(first):
                pin.listed = True  # (an HLS playlist: the request joins it, ``_requested``)
            return None
        if not pin.info.joined:
            pin.listed = False
        return await self._promoted(form, plan) if form.padding is not None else plan

    async def _promoted(self, form: formed.Form, plan: finalform.Plan) -> finalform.Plan:
        """A FLAC file's plan whose padding was not chosen by the silent placeholder's size
        (chosen before the file's size was told, or as a play began with it): when the
        output has that size after all, the keep is not told that it is prepared."""
        if plan.kind == "flac" and plan.total is not None:
            silent = await self._silent(form)
            if silent is not None and plan.total == silent:
                plan.tagged = False
                plan.outcome.prepared = None
        return plan

    def _final_of(
        self,
        pin: Pin,
        form: formed.Form,
        plan: finalform.Plan,
        size: int | None,
        etag: str | None,
        expect: Known | None,
    ) -> Final:
        """The output of ``plan`` over the link's file (``size``, ``etag``: the add-on's
        own), as clients know it. Its strong entity tag is Shijhon's own ("sf-"), and names
        this output of this file alone: made of what Shijhon wrote, the output's size, and
        the file at the add-on - the add-on, its track there, its size and its strong tag
        (an add-on's tag says nothing beyond its own track: two add-ons' files may have
        the same one) - and what the plan read of it (``finalform.Plan.head``: a link
        that gives other first bytes under the same size and tag names another output).
        Never where the link points. Without a strong tag of the add-on's nothing tells
        that two answers are of the same bytes, and the output has none; nor has one
        whose size is not known."""
        tag = None
        if etag and plan.total is not None:
            made = finalform.digest(
                plan.digest, pin.source.id, pin.track_id, size, etag, plan.total, plan.head
            )
            tag = f'"sf-{made[:32]}"'
        validator = tag or f"final {plan.digest[:32]} {size} link {pin.info.url}"
        final = Final(
            plan.total, tag, validator, plan.digest, plan.recipe, (size, etag),
            (pin.source.id, pin.track_id), plan.outcome, plan.head, plan.padding,
        )  # fmt: skip
        # The play's file, and the link's, as their first answer named it: every later
        # answer names it the same way (also one that came with a tag the first had not,
        # or by a renewed link that is shown to give the same file).
        for known in (expect.final if expect is not None else None, form.final):
            if known is not None and known.total == final.total and known.same(final):
                return known
        return final

    async def _formed(
        self,
        pin: Pin,
        requested: ByteRange | None,
        head: bool,
        headers: dict[str, str],
        hop: Callable[[httpx.URL], Awaitable[None]],
        expect: Known | None,
        form: formed.Form,
    ) -> tuple[httpx.Response | None, Callable[[], None] | None]:
        """A direct link's answer in final form (``delivery/finalform.py``), as a ranged
        source's would be - in the output's coordinates, with what it is (``FINAL``) and
        the add-on's file it is made of (``SOURCE``) - or the add-on's own answer: one that
        is no audio, or audio that is not planned (served as it is); with it, what ends
        its audio opening at the add-on, where the caller has to. (None, None): not
        planned, and nothing was asked for the request itself - it is asked as it is.

        The client's range is resolved against the output; only the source's spans it maps
        to are asked for, each by the file's strong ETag once one is known, and all of
        them before the answer's headers (``formed.Reads``). A request from the file's
        start reads the plan off its own answer; one that starts further on, in a file not
        planned yet, asks for the file's first bytes and - beside that request, not after
        it - for the source from where its range can start at the earliest (``_cold``).

        A file whose first answer named no strong ETag while a later one does is not shown
        to be one file: the request is begun again by that tag, every answer then to say it
        itself; and when that fails too, it is answered from one answer of the add-on's
        alone, read from the file's start - whatever it takes, never bytes of two files.

        A link that answers as expired (it may give only so many answers) is replaced by a
        new one for the same track, before the headers and after them alike, and the
        request made again by the file's strong ETag (``RENEWALS``): what the add-on
        protocol says a strong ETag names stays the file's on every link. Without a strong
        ETag known, nothing would tell the new link's answer to be of the same file: the
        expired answer is the request's (its routing asks for a new link, and shows it to
        be the play's file by its first bytes). When no new link can be had, the request
        has no answer of the file (``formed.Spent``)."""
        http, pace = pin.source.http, pin.source.pace
        urgency = pacing.current()
        # (New links asked for by this request, and its answers that came by a new link.)
        renewed = [0, 0]

        async def renew(seen: StreamInfo) -> bool:
            """A new link in place of ``seen``, which answered as expired (another request
            may have one already); whether there is one now."""
            if pin.info is not seen:
                return True
            if pin.relinking is None:
                pin.relinking = anyio.Lock()
            async with pin.relinking:
                if pin.info is not seen:
                    return True
                if renewed[0] >= RENEWALS:
                    return False
                renewed[0] += 1
                try:
                    with anyio.fail_after(RENEW_SECONDS):
                        info = await _link(pin.source, pin.track_id, [])
                except Exception as exc:  # (none to be had: the request's answer says so)
                    log.info("%s: no new link (%s)", pin.source.name, type(exc).__name__)
                    return False
                if info.transport != seen.transport:
                    return False
                pin.info = info
                log.info("%s: a link answered as expired: asked for a new one", pin.source.name)
                return True

        async def ask(
            span: str | None,
            tag: str | None,
            *,
            spare: bool = False,
            admitted: Callable[[], None] | None = None,
        ) -> tuple[httpx.Response, Callable[[], None] | None]:
            for again in range(RENEWALS_AT_ONCE + 1):
                link = pin.info
                own = dict(link.headers)
                own["accept-encoding"] = "identity"
                own.pop("if-match", None)
                if span is not None:
                    own["range"] = span
                if tag:
                    own["if-match"] = tag
                request = http.build_request("GET", link.url, headers=_wire(own))
                began: Callable[[], None] | None = None
                if pace is not None and spare:
                    began = pace.open_free()
                    if began is None:
                        raise formed.NoOpening
                elif pace is not None:
                    began = await pace.open()
                if admitted is not None:
                    admitted()
                    admitted = None
                try:
                    response = await pacing.send(
                        http, request, turn=hop, private=tuple(link.headers)
                    )
                except BaseException:
                    if began is not None:
                        began()
                    raise
                if response.status_code not in _SPENT or not tag:
                    if again:
                        renewed[1] += 1  # (by a link renewed in place, for Diagnostics)
                    return response, began
                # The link answers no more: a new one, and the same request by the tag.
                if began is not None:
                    began()
                with anyio.CancelScope(shield=True):
                    await response.aclose()
                if again == RENEWALS_AT_ONCE or not await renew(link):
                    break
            raise formed.Spent(f"{formed.SPENT} (HTTP {response.status_code})")

        def free() -> bool:
            """Whether a request that never waits may be made now."""
            return pace is None or pace.opening_free

        def waits() -> bool:
            """Whether a request this one needs would wait for an opening now (the song
            being played never does)."""
            if pace is None or pace.opening_free:
                return False
            return urgency is None or urgency.level > pacing.PLAY

        def refused(response: httpx.Response) -> None:
            """An answer to a request made beside the first one, which is no audio."""
            if response.status_code == 429:
                named = pacing.retry_after(response.headers.get("retry-after"))
                self._rate_limited(pin.source, named, audio=True)

        size = pin.size if pin.size is not None else expect.size if expect is not None else None
        etag = pin.etag or (expect.etag if expect is not None else None)
        torn = [False]  # (a torn answer was asked again once)

        async def attempt(
            tag: str | None, proven: bool = False, single: bool = False
        ) -> tuple[httpx.Response | None, Callable[[], None] | None]:
            reads = formed.Reads(
                ask, tag=tag, total=size, refused=refused, free=free, waits=waits, proven=proven
            )
            reads.single = single
            if pin.head is None:
                reads.note_head(HEAD_BYTES, partial(self._noted_head, pin))
            try:
                answered = await self._formed_from(reads, ask, pin, requested, head, expect, form)
                if answered[0] is not None:
                    answered[0].extensions[RELINKED] = renewed  # (as its answers come)
                if answered[0] is None:  # (not planned: asked as it is, by its own request)
                    with anyio.CancelScope(shield=True):
                        await reads.aclose()
                return answered
            except formed.Torn:
                # A partial answer whose lengths disagree is no answer to make anything of:
                # it is closed before any header goes out, and nothing is decided for the
                # link by it. The request is begun once more when an opening at the
                # add-on is free at once; else, or when that one is torn too, it fails.
                with anyio.CancelScope(shield=True):
                    await reads.aclose()
                if reads.planned or torn[0] or not free():
                    raise
                torn[0] = True
                log.info("%s: a partial answer whose lengths disagree: asked again",
                         pin.source.name)  # fmt: skip
                return await attempt(tag, proven, single)
            except formed.Answered as exc:  # (no audio: the caller's to judge)
                with anyio.CancelScope(shield=True):
                    await reads.aclose()
                if exc.response.status_code == 416:
                    # A span of the file the plan was made for is not there any more:
                    # another file (never its own size passed on for the song's).
                    with anyio.CancelScope(shield=True):
                        await exc.response.aclose()
                    raise _Changed("size changed") from None
                return exc.response, None
            except BaseException:
                with anyio.CancelScope(shield=True):
                    await reads.aclose()
                raise

        try:
            return await attempt(etag)
        except formed.Retagged as exc:
            named = exc.tag
        log.debug("%s: a file's later answer has a tag its first had not", pin.source.name)
        try:
            return await attempt(named, proven=True)
        except formed.Spent:
            raise
        except formed.Changed:
            return await attempt(None, single=True)

    def _reads_length(self, pin: Pin, asked: ByteRange | None, head: bool) -> bool:
        """Whether the request's answer is one the link's audio is checked by (``_verify``):
        from the file's start, on a link not checked yet."""
        return not head and not pin.checked and (asked is None or asked.start == 0)

    async def _formed_from(
        self,
        reads: formed.Reads,
        ask: formed.Ask,
        pin: Pin,
        requested: ByteRange | None,
        head: bool,
        expect: Known | None,
        form: formed.Form,
    ) -> tuple[httpx.Response | None, Callable[[], None] | None]:
        asked = requested if requested is not None else ByteRange(0, 0) if head else None
        single = reads.single
        cold = not (single or asked is None or asked.start == 0)
        if form.coming is not None and cold and not await self._tagged(form, TAGS_SECONDS):
            return None, None  # (no tags: as it is)
        front = self._reads_length(pin, asked, head)
        if front:
            reads.fronting(PEEK_BYTES)
        own = form is pin.form
        told = reads.total is not None or reads.tag is not None
        seen = (reads.total, reads.tag) if told else form.seen
        size, etag = seen if seen is not None else (None, None)
        plan: finalform.Plan | None = None
        if seen is not None and not single:
            if self._generation(pin, size, etag) in form.plain:
                return None, None
            # One plan for each file the link gives and these tags, whatever asks first.
            plan = self._plan_kept(pin, form, self._generation(pin, size, etag))
        again = False
        if (
            plan is not None
            and plan.total is None
            and not form.unsized
            and asked is not None
            and asked.start != 0
        ):
            # The file's whole answer told no size, and a range of it is asked for: a
            # range's answer may tell it (one answer without a size settles nothing for
            # the link) - the file's first part is asked for as a range.
            plan, again = None, True
        if plan is None and (single or asked is None or asked.start == 0):
            # From the file's start: the plan is read off the request's own answer
            # (asked for a little more than a short range, which the plan may need). Its
            # request waits for no other one's; the requests that start further on wait
            # for its plan (``Form.starting``).
            form.starting += 1
            try:
                span = None
                if asked is not None and not single:
                    last = "" if asked.end is None else max(asked.end, formed.HEAD_FETCH - 1)
                    span = f"bytes=0-{last}"
                response, began = await ask(span, reads.tag)
                try:  # (an answer that does not say what it is: its first bytes tell)
                    if pin.listed is None:
                        response = await _sniffed(response)
                except BaseException:
                    if began is not None:
                        began()
                    raise
                if response.status_code not in (200, 206) or _a_manifest(response):
                    return response, began
                try:
                    start, _, _ = formed.told(response)
                except httpx.RemoteProtocolError:
                    return response, began  # (a broken answer: said so as before)
                if not formed.plain(response):
                    # Encoded, though asked not to: no bytes to plan, and this answer is
                    # passed on as it is. (It settles nothing for the link: another
                    # answer of its file may be planned.)
                    return response, began
                try:
                    await reads.adopt(response, began, span)
                except BaseException:
                    if began is not None:
                        began()
                    with anyio.CancelScope(shield=True):
                        await response.aclose()
                    raise
                size, etag = reads.total, reads.tag
                if etag is None:
                    self._tagless.add(pin.source.id)
                else:
                    self._tagless.discard(pin.source.id)
                if start != 0:  # (not what was asked for: as the add-on answered)
                    return _as_asked(response, reads, asked), None
                if form.coming is not None and not await self._tagged(form, TAGS_GRACE):
                    # (Its tags were not to be had in time: as the add-on sent it.)
                    if not reads.replayable:
                        return None, None
                    return _as_asked(response, reads, asked), None
                plan = await self._decided(
                    pin, form, size, etag, partial(self._planned, reads, pin, form, size, etag)
                )
                if plan is None:
                    # No layout Shijhon writes tags into: as it is - passed on from its
                    # start when all of it is at hand still, else asked for anew.
                    if not reads.replayable:
                        return None, None
                    return _as_asked(response, reads, asked), None
            finally:
                form.starting -= 1
                form.wake()
        elif plan is None:
            assert asked is not None
            plan = await self._cold(reads, pin, form, asked, again)
            size, etag = reads.total, reads.tag
            if plan is None:
                return None, None
        reads.planned = True
        total = plan.total
        first, status = 0, 200
        last_byte = None if total is None else total - 1
        unsatisfiable = False
        if asked is not None and total is not None and not single:
            span_asked = asked.resolve(total)
            if span_asked is None:
                unsatisfiable = True
            else:
                (first, last_byte), status = span_asked, 206
        urgency = pacing.current()
        warming = urgency is not None and urgency.level >= pacing.WARM
        tail_at = plan.tail if plan.ending() is None else None
        if (
            tail_at is not None
            and not head
            and not unsatisfiable
            and (warming or last_byte is None or last_byte >= tail_at)
        ):
            # The answer has bytes of the file's last part, which is written anew (an
            # index after the audio): the source's is read whole and written before the
            # headers - what it turns out to be is settled then, for every request (one
            # whose bytes all come before it reads none of it). An add-on that gives no
            # part of a file by itself has it written when its bytes get there. A song
            # warmed ahead has it read then, whatever is asked for: its play, and a
            # seek into it, wait for nothing more.
            assert plan.source_total is not None
            tail = await reads.aside(tail_at, plan.source_total - tail_at)
            if tail is not None:
                if len(tail) != plan.source_total - tail_at:
                    raise formed.Changed("a shorter file than it said")
                plan.ending(tail)
        want = None if head or unsatisfiable else formed.needed(plan, first, last_byte)
        if want is not None:
            await reads.cover(want[0], want[1], front=front)
            if reads.unranged and first > 0 and total is not None:
                # An add-on that ignores ranges sent the whole file: the whole output
                # is the answer (cut to the range for the client by ``_answer``), so
                # that every byte Shijhon received of it is held, as before.
                first, last_byte, status = 0, total - 1, 200
        elif reads.first is None and pin.size is None:
            await reads.begin(0)  # (a link that has answered nothing yet: its file)
        size = reads.total if reads.total is not None else size
        etag = reads.tag
        if plan.source_total is not None and size is not None and size != plan.source_total:
            raise formed.Changed("size changed")
        final = self._final_of(pin, form, plan, size, etag, expect)
        if form.final is None:
            form.final = final
        if own and pin.final is None:
            pin.final = form.final
        extensions: dict[str, Any] = {FINAL: final, SOURCE: (size, etag)}
        nothing = formed.Formed(reads, plan, 1, 0)
        if unsatisfiable:
            out = {"content-range": f"bytes */{total}"}
            return httpx.Response(416, headers=out, stream=nothing, extensions=extensions), None
        out = {"accept-ranges": "bytes"}
        if last_byte is not None:
            out["content-length"] = str(last_byte - first + 1)
        elif reads.first is not None:
            given = reads.first
            framed = "chunked" in given.headers.get("transfer-encoding", "").lower()
            extensions[FRAMED] = framed or given.http_version in ("HTTP/2", "HTTP/3")
        kind = reads.first.headers.get("content-type") if reads.first is not None else None
        if kind or pin.content_type:
            out["content-type"] = kind or pin.content_type or ""
        if status == 206:
            out["content-range"] = f"bytes {first}-{last_byte}/{total}"
        if front and first == 0:
            extensions[SOURCE_HEAD] = partial(self._source_head, reads, plan)
            if last_byte is None or (total is not None and last_byte == total - 1):
                extensions[SOURCE_RAW] = reads.raw  # (the whole file is the answer)
        body = nothing if head else formed.Formed(reads, plan, first, last_byte)
        return httpx.Response(status, headers=out, stream=body, extensions=extensions), None

    @staticmethod
    async def _source_head(
        reads: formed.Reads, plan: finalform.Plan, done: Callable[[bytes], bool], limit: int
    ) -> tuple[bytes, bool, int | None]:
        """For the checks of the add-on's own audio: its file's first bytes as it sent
        them, whether there is nothing to decide on (``formed.Reads.peek``), and the size
        to read them against (None: the file's). When those bytes are not at hand - the
        request went on past a large tag of the file's own -, what the plan read of the
        audio's start tells the same (``finalform.Plan.facts``)."""
        first, ended = await reads.peek(done, limit)
        if not done(first) and not ended and plan.facts is not None and done(plan.facts[0]):
            return plan.facts[0], False, plan.facts[1]
        return first, ended, None

    async def _cold(
        self,
        reads: formed.Reads,
        pin: Pin,
        form: formed.Form,
        asked: ByteRange,
        again: bool = False,
    ) -> finalform.Plan | None:
        """The plan for a request that starts further on in a file not planned yet, without
        a round trip of its own before the audio: the file's first bytes are asked for, and
        - at the same time - the source from a little before where the client's range can
        start at the earliest (the output's offset less what a plan adds at most:
        ``finalform.added_bound``; what a plan takes out of the file only moves its audio
        further on - and when the plan says how much it takes out, a tag or a cover of the
        file's own, the source is asked for again from that much further on, at once).
        Once the plan is there, that second answer serves when it is of the first part's
        file by its strong ETag and the bytes needed start within
        ``formed.DISCARD_BYTES`` of its start (``formed.Reads.cover``); else it is given up
        and the span asked for exactly.

        The second request is made only by an opening at the add-on that is free at once,
        after the first part's has its own, and gives it back when a request the plan
        needs would wait (``formed.Reads``): it never stands in the plan's way. An add-on
        whose audio comes without a strong ETag gets none: nothing would tell its answer
        to be of the first part's file."""
        if form.bound is None:
            form.bound = finalform.added_bound(form.recipe)
        bound = form.bound

        def beside_from(skipped: int) -> tuple[str, int | None]:
            if asked.start is None:  # (its last bytes are the source's last bytes too)
                return f"bytes=-{asked.end}", None
            start = max(0, asked.start - bound + skipped)
            last = "" if asked.end is None else asked.end + skipped + formed.DISCARD_BYTES
            return f"bytes={start}-{last}", start

        untagged = pin.source.id in self._tagless or (pin.size is not None and pin.etag is None)
        speculates = not untagged and not reads.single
        since = anyio.current_time()
        began = False
        asked_from = 0  # (what the plan had said it takes out when the span was asked for)
        plan: finalform.Plan | None = None
        failure: Exception | None = None
        async with anyio.create_task_group() as beside:

            def begin() -> None:
                nonlocal began
                if speculates and not began:
                    began = True
                    beside.start_soon(reads.speculate, *beside_from(0))

            def further(skipped: int) -> None:
                # (A tag or cover of the file's own lies before its audio: what was asked
                # for beside the first part starts too early to be of much use. Asked for
                # again only for that - not for every small block the plan passes.)
                nonlocal asked_from
                tagged = began and asked.start is not None and reads.tag is not None
                if tagged and skipped - asked_from >= formed.RACE_BYTES:
                    asked_from = skipped
                    beside.start_soon(reads.speculate, *beside_from(skipped))

            reads.on_skipped = further
            try:
                async with form.lock:  # (one request reads the first part, for all)
                    plan = await self._head_plan(reads, pin, form, again, begin)
                serves = False
                if plan is not None and plan.total is not None:
                    resolved = asked.resolve(plan.total)
                    want = formed.needed(plan, *resolved) if resolved is not None else None
                    # (Not when the first part's own answer holds the range already.)
                    serves = (
                        want is not None and not reads.at_hand(*want) and reads.spare_could(want[0])
                    )
                if serves and reads.speculating:
                    # Its answer is not there yet (it was asked for a moment ago, when
                    # the plan was another request's to make; or the add-on is slow with
                    # it): it gets a bounded time from when it was asked for - then it
                    # is given up, and the span asked for exactly.
                    took = anyio.current_time() - since
                    allowed = max(SPARE_GRACE, 2 * took)
                    with anyio.move_on_after(max(0.0, allowed - reads.spare_age)):
                        await reads.spare_settled()
                    serves = not reads.speculating
                if not serves:
                    await reads.drop_spare()
                    beside.cancel_scope.cancel()
            except Exception as exc:  # (raised below: not as the group's)
                failure = exc
                beside.cancel_scope.cancel()
            finally:
                reads.on_skipped = None
        if failure is not None:
            raise failure
        return plan

    async def _head_plan(
        self,
        reads: formed.Reads,
        pin: Pin,
        form: formed.Form,
        again: bool,
        beside: Callable[[], None],
    ) -> finalform.Plan | None:
        """The link's plan for a request that has no answer from the file's start: the one
        a request from the start is making now (waited for: its answer is on its way), or
        one made off the file's first part, asked for by a request of its own. None: the
        file is not planned. ``again``: the plan there is knows no size for the file - the
        first part is asked for, as a range, whose answer may tell it. ``beside``: called
        when the request for the source beside the first part may be made - at once when
        the plan is another request's to make, else when this one's own request for the
        first part has its opening at the add-on."""
        while not (again and not form.unsized):
            told = reads.total is not None or reads.tag is not None
            seen = (reads.total, reads.tag) if told else form.seen
            if seen is not None:
                generation = self._generation(pin, *seen)
                if generation in form.plain:
                    return None
                plan = self._plan_kept(pin, form, generation)
                if plan is not None:
                    # (The file as the plan's request saw it: what this one's answers
                    # are held to.)
                    reads.identify(*seen)
                    return plan
            if not form.starting and not form.making:
                break
            beside()
            await form.changed.wait()
        await reads.begin(admitted=beside)
        size, etag = reads.total, reads.tag
        if etag is None:
            # (Its first part names no file: no second answer is told to be of it.)
            self._tagless.add(pin.source.id)
            await reads.drop_spare()
        else:
            self._tagless.discard(pin.source.id)
        if reads.rangeless:
            await reads.drop_spare()  # (it sends the whole file whatever is asked)
        form.unsized = form.unsized or size is None
        return await self._decided(
            pin, form, size, etag, partial(self._planned, reads, pin, form, size, etag)
        )


def _serves(form: formed.Form, recipe: finalform.Recipe, padding: int | None) -> bool:
    """Whether ``form`` makes the file a play with these tags (and a FLAC file's padding:
    None, any) is served: its own padding, or the one its first answer was made with."""
    if form.recipe != recipe:
        return False
    if padding is None or form.padding == padding:
        return True
    return form.final is not None and form.final.padding == padding


def _same_plan(one: finalform.Plan, other: finalform.Plan) -> bool:
    """Whether two plans of one file (its size, its strong ETag) are the same output:
    made the same way, of the same first bytes."""
    return (one.kind, one.digest, one.total, one.head) == (
        other.kind, other.digest, other.total, other.head,
    )  # fmt: skip


def _as_asked(
    response: httpx.Response, reads: formed.Reads, asked: ByteRange | None
) -> httpx.Response:
    """An add-on's answer served as it is after a plan read its first bytes: the same
    answer, its body from its start again - and cut back to the range the client asked for
    when more was asked of the add-on for the plan."""
    headers = response.headers
    limit = None
    if response.status_code == 206 and asked is not None and asked.end is not None:
        start, last, total = formed.told(response)
        if last is not None and last > asked.end:
            limit = asked.end - start + 1
            headers = httpx.Headers(
                [
                    (key, value)
                    for key, value in response.headers.raw
                    if key.lower() not in (b"content-range", b"content-length")
                ]
            )
            size = "*" if total is None else str(total)
            headers["content-range"] = f"bytes {start}-{asked.end}/{size}"
            headers["content-length"] = str(limit)
    return httpx.Response(
        response.status_code,
        headers=headers,
        stream=formed.Raw(reads, limit),
        extensions=dict(response.extensions),
    )

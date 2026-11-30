"""Reading an add-on's file for an answer in final form (``delivery/finalform.py``).

A client's range is resolved in the output's coordinates, and only the spans of the source
it maps to are asked of the add-on:

- ``Reads`` is the add-on's file as one request reads it: the answer it has open, read on
  in order. A span ahead of it (the audio behind a file's own cover) is reached by reading
  past what lies between, by a request for where it starts, or - when more than
  ``RACE_BYTES`` lie between and an opening at the add-on is free - by both at once,
  whichever has the byte first. Nothing read past is kept. What a plan read stays in
  memory until the body has passed it: no byte is asked for twice.
- **One file.** Every answer the request reads must be of the file its first one was of:
  audio (200 or 206), not encoded, of the same size, and of the same strong ETag - each
  request after the first names that tag (``If-Match``), and an answer with another one,
  or one that says none though it was not asked by it, is refused (``Changed``). A file
  whose first answer has no strong ETag is told by its link and size alone, as its
  answers are joined elsewhere (``delivery/retain.py``); when a later answer of it comes
  with a tag, nothing shows that the first one was of that file, and the request is begun
  again by that tag (``Retagged``).
- **Before the headers.** ``cover`` makes sure that every byte the answer needs comes from
  memory or from one answer that is open, and that this answer says it holds them: nothing
  is asked of the add-on once the client has its headers, so no refusal of the add-on's
  can cut an answer short that was promised.
- **A spare answer.** A request that starts in the middle of a file not planned yet asks
  for the file's first part and, beside it, for the source from a little before where the
  range can start at the earliest (``speculate``) - only by an opening that is free at
  once, which it gives back as soon as a request the plan needs would wait for one. Once
  the plan is there, that answer is the open one when it is of the first part's file by
  its tag and covers what is needed within ``DISCARD_BYTES``; else it is closed and the
  span asked for exactly.
- ``Formed`` is the answer's body: the plan's own bytes and the source's, cut to the
  range; an M4A's last part (its ``moov`` after its audio) is made once the source's came,
  and an MP3's last 128 bytes are looked at when the stream reaches them.

Every request to the add-on goes through the caller's ``ask`` (its link, its conditions,
the add-on's limits). An answer that is no audio is not the reader's to judge: ``Answered``
hands it back, or the caller's ``refused`` is told of it.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import anyio
import httpx

from shijhon.delivery import conditions
from shijhon.delivery.finalform import (
    HEAD_LIMIT,
    TRAILER,
    Outcome,
    Plan,
    Prepared,
    Recipe,
    trailed,
)

# Asked of a source for its plan when no answer from its start is open (a request that
# starts further on): most files tell their layout well within it. Read only as far as the
# plan asks.
HEAD_FETCH = 128 * 1024
SKIP_BYTES = 256 * 1024  # read past in an open answer rather than asked for anew
DISCARD_BYTES = 512 * 1024  # read past in a spare answer, at most, to reach the span needed
# More than this to read past: a request for the place itself is made beside the reading,
# and the first to have the byte is used.
RACE_BYTES = 64 * 1024
_YIELD_SECONDS = 0.05  # a reading that lost such a race is given this long to stop cleanly
_SPAN = re.compile(r"bytes (\d+)-(\d+)/(\d+|\*)")
_ASKED = re.compile(r"bytes=(\d+)-(\d*)")

# How a span of the source is asked of the add-on: its Range header (None: none) and the
# strong ETag to ask it by (``If-Match``; None: as the request began) -> its answer, and
# what tells the add-on's limits that its first bytes came. ``spare``: only by an opening
# that is free at once (``NoOpening`` when none is); ``admitted``: called when the request
# has its opening, before it is sent.
Ask = Callable[..., Awaitable[tuple[httpx.Response, Callable[[], None] | None]]]


class Answered(Exception):
    """The add-on answered a request for a span with no audio: its answer (open)."""

    def __init__(self, response: httpx.Response) -> None:
        super().__init__(f"HTTP {response.status_code}")
        self.response = response


class Changed(Exception):
    """An answer is not of the file the request's first one was of (why)."""


class Retagged(Changed):
    """A later answer names its file by a strong ETag (``tag``), and the request's first
    one named none: nothing shows that they are of one file."""

    def __init__(self, tag: str) -> None:
        super().__init__("an answer with a tag for a file that had none")
        self.tag = tag


SPENT = "the add-on's links to the file answer no more"


class Spent(Changed):
    """The add-on's link to the file answers no more (it expired, or gives no more
    answers), and no new one could be had for the request: no answer of the file is to
    be had now. (Not another file: one that is, is ``Changed``.)"""


class NoOpening(Exception):
    """No opening at the add-on is free at once (for a request that never waits for one)."""


class TooLarge(Exception):
    """A plan asked for more of the file than may be held."""


class Torn(httpx.RemoteProtocolError):
    """A partial answer says what it holds two ways that disagree (its ``Content-Range``,
    its ``Content-Length``): no answer to make a file in final form of."""


class _Unranged(Exception):
    """The add-on answered a request for a part of the file with the whole file."""


@dataclass(frozen=True)
class Final:
    """A song's file in its final library form, as clients are sent it: its size (None:
    not known - an add-on that tells none), its strong entity tag (Shijhon's own; None:
    none can be given), what tells the file held of it from another
    (``retain.Representation``), and what it is made of - the tags, and the add-on's file:
    its add-on and track (``scope``), its size and strong tag (``source``) and a digest of
    what its plan read of it - its layout and its audio's first bytes (``head``). Never
    where a link points: a link is renewed, and its file stays the file. ``outcome``:
    what the keep is told of the whole file. (It holds no plan: the records of songs
    played outlive the plans, which hold a file's first part each.)"""

    total: int | None
    etag: str | None
    validator: str
    digest: str  # of what Shijhon wrote of it (``finalform.Plan.digest``; a DASH file's tag)
    recipe: Recipe
    source: tuple[int | None, str | None]
    scope: tuple[int, str] = (0, "")
    outcome: Outcome = field(default_factory=Outcome, compare=False, repr=False)
    head: str = ""
    # A FLAC file's padding as its plan chose it (``finalform.Plan.padding``): a play that
    # goes on by a renewed link has its file made with the same padding.
    padding: int | None = None

    @property
    def prepared(self) -> Prepared | None:
        """What the keep is told of the whole file; None: not known to carry the tags."""
        return self.outcome.prepared

    def same(self, other: Final | None) -> bool:
        """Whether ``other`` is the same output: the same bytes for every range - of the
        same file at the same add-on, made the same way. The file is told by its add-on's
        track, its size and its strong ETag (the add-on protocol: one track's strong ETag
        names the same bytes whatever link gives them), and by what each one's plan read
        of it: every link's own first bytes are read for its plan, so a link that gives
        another file under the same size and tag is told apart as far as those bytes
        show. (Without a strong ETag the link itself is part of what names the file, and
        another link is the caller's to show: ``Deliverer._held_to``. A tag only one of
        them has is no difference: an add-on may begin to send one for the file a play
        started without.)"""
        if other is None or (self.digest, self.scope) != (other.digest, other.scope):
            return False
        if self.total is not None and other.total is not None and self.total != other.total:
            return False  # (a size not told when one of them was made is no difference)
        if self.head != other.head:
            return False
        if self.source[1] and other.source[1] and self.source[1] != other.source[1]:
            return False
        return self.etag is None or other.etag is None or self.etag == other.etag


@dataclass(eq=False)
class Form:
    """The final form one link's file is served in with one set of tags: decided once, and
    planned once, for each file the link turns out to give (``Deliverer._generation``: its
    size and its strong ETag - without one, the link itself). ``making``: the files a
    request is making the plan of now - the others wait for it, and one of them takes over
    when it leaves without one; ``plain``: those found not to be planned
    (``finalform.Unplanned``), served as they are. A request from the file's start reads
    the plan off its own answer (``starting``: how many are opening one now); one that
    starts further on has no answer to read it from, and waits for theirs - or, when none
    is under way, reads the file's first part itself, one such request at a time
    (``lock``), for all that wait with it. ``changed``: set, and replaced, whenever one of
    those things changes. ``seen``: the file as the last
    request that told it saw it. ``final``: what the link's first answer in this form
    named the output."""

    recipe: Recipe
    lock: anyio.Lock = field(default_factory=anyio.Lock)
    starting: int = 0
    changed: anyio.Event = field(default_factory=anyio.Event)
    making: dict[Any, anyio.Event] = field(default_factory=dict)
    plain: set[Any] = field(default_factory=set)
    # The files whose plan was made of this link's own bytes, each with what that plan
    # read and what it made (``finalform.Plan.head``, ``digest``): a plan another link's
    # request made is used only when this link's first bytes gave the same one.
    proved: dict[Any, tuple[str, str]] = field(default_factory=dict)
    # A FLAC file's padding as a play began with it (``Final.padding``), for that play's
    # requests on another link; None: chosen by the plan (``finalform.planning``).
    padding: int | None = None
    # The tags are being computed (a catalog song played before its commit: the tags its
    # placeholder will have, ``plays.Coming``): ``recipe`` is not there yet.
    coming: Any = None
    # They could not be had: the link's file is served as it is.
    untagged: bool = False
    seen: tuple[int | None, str | None] | None = None
    final: Final | None = None
    bound: int | None = None  # ``finalform.added_bound`` of its tags, once asked
    # A range of the file was asked for its size and told none either (its whole answers
    # tell none): not asked again.
    unsized: bool = False
    # The silent placeholder (library-relative), and its size once read: (size,).
    placeholder: str | None = None
    silent: tuple[int | None] | None = None

    def wake(self) -> None:
        """The requests waiting for a plan look again."""
        changed, self.changed = self.changed, anyio.Event()
        changed.set()


def strong(tag: str | None) -> str | None:
    """A strong entity tag, or None."""
    return conditions.strong(tag)


def told(response: httpx.Response) -> tuple[int, int | None, int | None]:
    """Where an answer's body starts in its file, its last byte there and the file's size,
    as far as it says."""
    if response.status_code == 206:
        found = _SPAN.fullmatch(response.headers.get("content-range", "").strip())
        if found is None:
            raise httpx.RemoteProtocolError("a partial answer that does not say which part")
        total = None if found[3] == "*" else int(found[3])
        return int(found[1]), int(found[2]), total
    length = response.headers.get("content-length", "")
    total = int(length) if length.isdigit() else None
    return 0, None if total is None else total - 1, total


def plain(response: httpx.Response) -> bool:
    """Whether an answer's body is the file's own bytes (not encoded)."""
    encoding = response.headers.get("content-encoding", "").strip().lower()
    return encoding in ("", "identity")


class _Body:
    """One audio answer of the add-on's, read in order."""

    def __init__(
        self,
        response: httpx.Response,
        began: Callable[[], None] | None,
        *,
        matched: bool,
        wanted: int = 0,
        span: str | None = None,
    ) -> None:
        self.response, self.matched = response, matched
        self._began = began
        self._chunks: AsyncIterator[bytes] = response.aiter_raw()
        start, last, total = told(response)
        if last is not None and (last < start or (total is not None and last >= total)):
            raise httpx.RemoteProtocolError("a partial answer whose part does not fit its file")
        length = response.headers.get("content-length", "").strip()
        said = last - start + 1 if response.status_code == 206 and last is not None else None
        if said is not None and length.isdigit() and int(length) != said:
            # (What it says it holds, said two ways that disagree: none is believed.)
            raise Torn("a partial answer whose length is not its part's")
        self.start = start
        self.at = start  # the file's offset of its next byte
        self.end = None if last is None else last + 1  # where it says it ends
        self.total = total
        self.tag = conditions.response_tag(response.headers)
        # It says it ends before what was asked of it does, and before the file's end (a
        # server that answers a range with less than was asked): what is missing is asked
        # for when its bytes are through, and the next request for the same span would be
        # answered no longer.
        asked = _ASKED.fullmatch(span or "")
        self.capped = False
        if response.status_code == 206 and asked is not None and self.end is not None:
            short = not asked[2] or self.end <= int(asked[2])
            self.capped = short and (total is None or self.end < total)
        # Asked for from here: read up to it whatever comes before (an add-on that ignores
        # ranges sends the file from its start).
        self.wanted = wanted
        self.whole = response.status_code == 200
        self.over = False
        self.ahead = b""
        self.dead = False  # a read of it was given up midway: nothing more comes of it

    @property
    def live(self) -> bool:
        return not self.dead and (bool(self.ahead) or not self.over)

    def started(self) -> None:
        began, self._began = self._began, None
        if began is not None:
            began()

    async def more(self) -> bytes:
        """Its next bytes (b"": it has ended)."""
        if self.ahead:
            data, self.ahead = self.ahead, b""
        elif self.over or self.dead:
            return b""
        else:
            data = b""
            self.dead = True  # (until the read returns: a read given up leaves it so)
            while not data:
                try:
                    data = await self._chunks.__anext__()
                except StopAsyncIteration:
                    self.over, self.dead = True, False
                    self.started()
                    return b""
            self.dead = False
            self.started()
        self.at += len(data)
        return data

    def back(self, data: bytes) -> None:
        """``data``, taken last, is given back: the next to come."""
        self.ahead = data + self.ahead
        self.at -= len(data)

    async def prime(self) -> bool:
        """Its first bytes are there (they stay its next ones); False: it has none."""
        data = await self.more()
        if data:
            self.back(data)
        return bool(data)

    async def close(self) -> None:
        self.started()
        with anyio.CancelScope(shield=True), contextlib.suppress(Exception):
            await self.response.aclose()


class Reads:
    """An add-on's file as one request reads it (see the module). ``tag``, ``total``: the
    file's strong ETag and size as far as they are known when the request begins (its
    link's, its play's). ``proven``: every answer must carry ``tag`` itself - being asked
    by it is not enough (a request begun again after ``Retagged``). ``free``: whether an
    opening at the add-on is free at once; ``waits``: whether a request made now would
    wait for one."""

    def __init__(
        self,
        ask: Ask,
        *,
        tag: str | None = None,
        total: int | None = None,
        refused: Callable[[httpx.Response], None] | None = None,
        free: Callable[[], bool] | None = None,
        waits: Callable[[], bool] | None = None,
        proven: bool = False,
    ) -> None:
        self._ask = ask
        self._refused = refused
        self._free = free
        self._waits = waits
        self._proven = proven
        self._open: _Body | None = None
        self._spare: _Body | None = None
        # The request's own answer from the file's start, left unread where a plan went on
        # further on: the add-on's file as it sent it can still be had of it (``raw``).
        self._own: _Body | None = None
        # What was read of the open answer in order, from ``_kept_at``: for a plan, and
        # then for the body (or for the answer as it is, when there is no plan).
        self._kept = bytearray()
        self._kept_at = 0
        self._keeping = False
        self._spans: list[tuple[int, bytes]] = []  # spans read before, elsewhere
        # The file's first bytes as they came in order, as far as someone wants them: the
        # link's record of them (``note_head``), the checks of the source's own audio
        # (``fronting``, ``peek``), the answer as the add-on sent it (``raw``).
        self._front = bytearray()
        self._front_limit = 0
        self._head_wanted = 0
        self.on_head: Callable[[bytes], None] | None = None
        self._skip = SKIP_BYTES
        self._spare_from: int | None = None
        self._speculation: anyio.CancelScope | None = None
        self._speculated = anyio.Event()  # set, and replaced, when a spare request ends
        self._speculated_at = 0.0  # when the spare request was made
        self._dropped = False  # bytes of the open answer were read past and not kept
        # A plan said so many bytes of the source are not in the output (``on_skipped``:
        # told the sum so far - the audio lies that much further on).
        self.skipped = 0
        self.on_skipped: Callable[[int], None] | None = None
        # The answer the request opened itself was left for one further on while a plan
        # read: it cannot be passed on from its start any more (``replay``).
        self.moved = False
        self.single = False  # nothing but the one answer open is read (``cover`` asks none)
        # A plan maps the request's ranges (told by what drives it): its answer is one in
        # final form, or none at all.
        self.planned = False
        # The add-on answered a request for a range with the whole file: it ignores
        # ranges, and every further request would bring the file from its start again -
        # none is made beside the answer open, which is read on to where it is needed.
        self.rangeless = False
        self.first: httpx.Response | None = None  # the first audio answer (the file's identity)
        self.total = total
        self.tag = tag
        # The file's first answer named it by no strong ETag, and none was known: a later
        # answer with one is not shown to be of the same file.
        self.tagless = False
        self.requests = 0

    # --- the add-on's answers ----------------------------------------------------------

    def _fits(self, body: _Body) -> str | None:
        """Why an audio answer is not of the request's file as far as it is known (None:
        it is). Nothing of the request's changes by it."""
        if not plain(body.response):
            return "an encoded answer"
        if body.total is not None and self.total is not None and body.total != self.total:
            return "size changed"
        if self.tag is not None:
            if body.tag is not None and body.tag != self.tag:
                return "representation changed"
            if body.tag is None and (self._proven or not body.matched):
                # (The file has a strong tag, and this answer was not asked by it - or
                # must say it itself: nothing says it is of that file.)
                return "an answer that does not say which file it is of"
        return None

    def _take(self, body: _Body) -> None:
        """An audio answer is taken for the request's file (``Changed`` when it is not):
        the first one tells what the file is."""
        why = self._fits(body)
        if why is not None:
            raise Changed(why)
        if self.tag is None and body.tag is not None and (self.first is not None or self.tagless):
            raise Retagged(body.tag)
        if self.first is None:
            self.first = body.response
            self.tagless = self.tagless or (self.tag is None and body.tag is None)
        self.total = body.total if body.total is not None else self.total
        self.tag = self.tag or body.tag

    def identify(self, total: int | None, tag: str | None) -> None:
        """The file as another request of its link saw it (a plan shared with this one)."""
        self.total = total if self.total is None else self.total
        self.tag = self.tag or tag
        self.tagless = self.tagless or self.tag is None

    def _seen(self, offset: int, data: bytes) -> None:
        """The file's first bytes, noted as they come in order."""
        have = len(self._front)
        if offset <= have < self._front_limit:
            self._front += data[have - offset :][: self._front_limit - have]
        if self.on_head is not None:
            wanted = self._head_wanted
            if self.total is not None:
                wanted = min(wanted, self.total)
            if len(self._front) >= wanted:
                tell, self.on_head = self.on_head, None
                tell(bytes(self._front[:wanted]))

    def note_head(self, size: int, tell: Callable[[bytes], None]) -> None:
        """``tell`` the file's first ``size`` bytes (fewer: a shorter file) once they came."""
        self._head_wanted, self.on_head = size, tell
        self._front_limit = max(self._front_limit, size)

    def fronting(self, limit: int) -> None:
        """The file's first bytes are wanted as the add-on sends them, up to ``limit``
        (``peek``, ``raw``)."""
        self._front_limit = max(self._front_limit, limit)

    def note_skipped(self, size: int) -> None:
        """A plan says ``size`` more bytes of the source are not in the output."""
        self.skipped += size
        if self.on_skipped is not None:
            self.on_skipped(self.skipped)

    def _may_race(self) -> bool:
        if self.single or self.rangeless:
            return False
        return self._free is None or self._free()

    async def _make_way(self) -> None:
        """Before a request the plan or the answer needs: when it would wait for an opening
        at the add-on, the spare answer - unread, or not there yet - gives its own back."""
        if self._waits is not None and self._waits():
            await self.drop_spare()

    async def _asked(
        self,
        span: str | None,
        wanted: int,
        *,
        spare: bool = False,
        admitted: Callable[[], None] | None = None,
    ) -> _Body:
        """An audio answer to a request for ``span``, taken for the request's file;
        ``Answered`` when it is none."""
        if not spare:
            await self._make_way()
        self.requests += 1
        matched = self.tag is not None
        response, began = await self._ask(span, self.tag, spare=spare, admitted=admitted)
        if response.status_code not in (200, 206):
            if began is not None:
                began()
            raise Answered(response)
        try:
            body = _Body(response, began, matched=matched, wanted=wanted, span=span)
            self._take(body)
            if spare and self.tag is not None and body.tag != self.tag:
                # (An answer asked for beside another one says itself which file it is
                # of: being asked by the tag is not enough for it.)
                raise Changed("an answer that does not say which file it is of")
            if body.at > wanted:
                raise Changed("another part of the file than asked for")
            self.rangeless = self.rangeless or (span is not None and body.whole)
        except BaseException:
            if began is not None:
                began()
            with anyio.CancelScope(shield=True), contextlib.suppress(Exception):
                await response.aclose()
            raise
        return body

    async def adopt(
        self,
        response: httpx.Response,
        began: Callable[[], None] | None = None,
        span: str | None = None,
    ) -> None:
        """The answer the request opened itself (audio, not encoded; ``span``: the range
        it was asked by): read on from here, what a plan reads of it kept."""
        body = _Body(response, began, matched=self.tag is not None, span=span)
        self._take(body)
        await self._replace(body, keeping=True)

    async def begin(
        self, last: int = HEAD_FETCH - 1, admitted: Callable[[], None] | None = None
    ) -> None:
        """The file's first bytes (up to ``last``) asked of the add-on by a request of
        their own, for a plan: its answer is the open one, read only as far as the plan
        asks - a few kilobytes of most files - and closed when the request moves on.
        Raises ``Answered`` when it is no audio."""
        body = await self._asked(f"bytes=0-{last}", 0, admitted=admitted)
        await self._replace(body, keeping=True)

    async def open(self, first: int, last: int | None = None) -> None:
        """A span of the file asked of the add-on, its answer the open one from here on.
        Raises ``Answered`` when it is no audio."""
        await self._replace(None, keeping=False)
        span = f"bytes={first}-{'' if last is None else last}"
        await self._replace(await self._asked(span, first), keeping=False)

    async def _replace(self, body: _Body | None, *, keeping: bool, keep_old: bool = False) -> None:
        old, self._open = self._open, body
        if self._kept:  # (what was read stays, for the plan and the body)
            self._spans.append((self._kept_at, bytes(self._kept)))
            self._kept, self._kept_at = bytearray(), self._kept_at + len(self._kept)
        if old is not None and old is not body:
            if keep_old and self._own is None and old.live and not old.start:
                self._own = old  # (as the add-on sent it, from where it was left)
            else:
                await old.close()
        if body is not None:
            self._kept, self._kept_at, self._keeping = bytearray(), body.at, keeping
            self._dropped = False

    @property
    def unranged(self) -> bool:
        """Whether the open answer is the whole file though a later part was asked for
        (an add-on that ignores ranges)."""
        body = self._open
        return body is not None and body.whole and body.wanted > 0

    def spare_could(self, at: int) -> bool:
        """Whether the span asked for beside the first part (``speculate``) can serve the
        file's bytes from ``at``, as far as what was asked tells - and the file's first
        answer named it by a tag, by which the spare one is told to be of it."""
        if self._speculation is None and self._spare is None:
            return False
        if self.tag is None:
            return False
        start = self._spare_from
        return start is None or start <= at <= start + DISCARD_BYTES

    async def speculate(self, span: str, wanted: int | None) -> None:
        """A span asked for beside the file's first part, before a plan says what is
        needed, by an opening that is free at once (none: not asked): its answer waits
        unread (``cover`` takes it when it serves). One that is no audio, or does not
        come, is no failure of the request's: the span is asked for exactly then. Its
        refusal for too many requests is told (``refused``). ``wanted``: where it starts
        (None: a suffix, wherever that starts). A span asked for so before replaces one
        asked for earlier. Not asked of an add-on that ignores ranges."""
        await self.drop_spare()
        if self.rangeless:
            return
        self._spare_from = wanted
        self._speculated_at = anyio.current_time()
        matched = self.tag is not None
        with anyio.CancelScope() as scope:
            self._speculation = scope
            try:
                try:
                    response, began = await self._ask(span, self.tag, spare=True, admitted=None)
                except NoOpening:
                    return
                except Exception:  # (not answered: asked for exactly, once the plan is there)
                    self.requests += 1
                    return
                self.requests += 1
                try:
                    if response.status_code not in (200, 206):
                        if began is not None:
                            began()
                        if self._refused is not None:
                            self._refused(response)
                        with anyio.CancelScope(shield=True), contextlib.suppress(Exception):
                            await response.aclose()
                        return
                    body = _Body(response, began, matched=matched, wanted=wanted or 0, span=span)
                    if wanted is None:
                        body.wanted = 1 if body.whole else body.at
                    if self._speculation is scope and not scope.cancel_called:
                        self._spare = body
                    else:  # (given up meanwhile)
                        await body.close()
                except BaseException as exc:
                    if began is not None:
                        began()
                    with anyio.CancelScope(shield=True), contextlib.suppress(Exception):
                        await response.aclose()
                    if not isinstance(exc, Exception):
                        raise
            finally:
                if self._speculation is scope:
                    self._speculation = None
                self._spare_told()

    def _spare_told(self) -> None:
        told, self._speculated = self._speculated, anyio.Event()
        told.set()

    @property
    def speculating(self) -> bool:
        """Whether the request for the spare answer is still on its way."""
        return self._speculation is not None

    @property
    def spare_age(self) -> float:
        """How long ago the spare answer was asked for (seconds)."""
        return anyio.current_time() - self._speculated_at

    async def spare_settled(self) -> None:
        """Until the request for the spare answer has ended: its answer is there, or it
        will not come."""
        while self._speculation is not None:
            await self._speculated.wait()

    async def drop_spare(self) -> None:
        """The spare answer is given up: the one that is there, the one on its way."""
        scope, self._speculation = self._speculation, None
        if scope is not None:
            scope.cancel()
            self._spare_told()
        spare, self._spare = self._spare, None
        if spare is not None:
            await spare.close()

    async def aclose(self) -> None:
        await self._replace(None, keeping=False)
        await self.drop_spare()
        own, self._own = self._own, None
        if own is not None:
            await own.close()
        self._kept, self._spans = bytearray(), []

    async def _more(self) -> bytes:
        """The open answer's next bytes (b"": it has ended), kept while a plan reads."""
        body = self._open
        if body is None:
            return b""
        at = body.at
        data = await body.more()
        if data:
            self._seen(at, data)
            if self._keeping:
                self._kept += data
        return data

    def _held(self, offset: int, size: int) -> bytes | None:
        """A span from memory, when all of it is there (to the file's end at most)."""
        if self.total is not None:
            size = max(0, min(size, self.total - offset))
        if size == 0:
            return b""
        if self._kept_at <= offset and offset + size <= self._kept_at + len(self._kept):
            at = offset - self._kept_at
            return bytes(self._kept[at : at + size])
        for start, data in self._spans:
            if start <= offset and offset + size <= start + len(data):
                return data[offset - start : offset - start + size]
        return None

    # --- reaching a place further on ------------------------------------------------------

    async def _past(self, body: _Body, offset: int, stop: list[bool] | None = None) -> bool:
        """``body`` read past up to ``offset``, nothing of it kept (its first bytes are
        noted as they pass, when it is the open answer); whether it got there. ``stop``:
        set meanwhile, the reading ends between two of its reads."""
        mine = body is self._open
        while body.at < offset and not (stop and stop[0]):
            at = body.at
            data = await body.more()
            if not data:
                return False
            if mine:
                self._seen(at, data)
                self._dropped = True
            if body.at > offset:
                body.back(data[len(data) - (body.at - offset) :])
        return body.at >= offset

    async def _reach(self, body: _Body, offset: int, span: str) -> _Body | None:
        """The answer that has the file's byte ``offset`` first: ``body``, read past up to
        it, or one to a request for ``span`` (which starts there) made beside that reading
        - by an opening that is free at once, and none when there is none. The other one
        is left as it is: ``body`` where its reading stopped, the request's answer closed.
        None: neither came to it."""
        stop = [False]
        won: list[_Body] = []
        other: list[_Body] = []
        failure: list[BaseException] = []
        reading = anyio.CancelScope()

        async def read_past() -> None:
            with reading:
                try:
                    reached = await self._past(body, offset, stop)
                except Exception as exc:  # (its answer broke off: the request's decides)
                    failure.append(exc)
                    return
                if reached and not won:
                    won.append(body)
                    asking.cancel()

        async def ask_there() -> None:
            with asking:
                try:
                    there = await self._asked(span, offset, spare=True)
                except NoOpening:
                    return
                except Exception as exc:  # (not to be had so: the reading decides)
                    if isinstance(exc, Answered):
                        with anyio.CancelScope(shield=True), contextlib.suppress(Exception):
                            await exc.response.aclose()
                    if isinstance(exc, Retagged):
                        failure.append(exc)
                    return
                other.append(there)
                try:
                    if not await there.prime() or not await self._past(there, offset):
                        return
                except httpx.HTTPError:
                    return
                if not won:
                    won.append(there)
                    stop[0] = True
                    # (The reading ends by itself between two reads: its answer stays
                    # whole. One that waits for bytes longer than a moment is given up.)
                    reading.deadline = anyio.current_time() + _YIELD_SECONDS

        asking = anyio.CancelScope()
        handed: _Body | None = None
        try:
            async with anyio.create_task_group() as both:
                both.start_soon(read_past)
                both.start_soon(ask_there)
            if not won:
                for exc in failure:
                    if isinstance(exc, Retagged):
                        raise exc
                return None
            handed = won[0]
            return handed
        finally:
            # (Whatever ends the race - also the request being given up while an answer
            # has its headers and no byte yet: an answer nobody was handed is closed, and
            # its opening at the add-on given back.)
            with anyio.CancelScope(shield=True):
                for there in other:
                    if there is not handed:
                        await there.close()

    # --- for a plan --------------------------------------------------------------------

    async def need(self, offset: int, size: int) -> bytes:
        """A span a plan asks for (fewer bytes only at the file's end): from what was
        read, else from the answer open for the plan - read on when the span comes soon
        there; when it lies further ahead (a file's own cover lies between), by reading
        past or by a request for where it starts, whichever has it first (``_reach``).
        Nothing is kept of what is read past, and no more than a plan may hold
        (``TooLarge``). An answer that ends before the span does, though the file goes
        on (an add-on that answers a range with less than was asked), is followed by a
        request for what is missing, as long as each brings more; a span that cannot be
        had whole so is no shorter file: it fails (nothing is decided by it)."""
        if size > HEAD_LIMIT:
            raise TooLarge
        found = self._held(offset, size)
        if found is not None:
            return found
        got = bytearray()
        idle = 0
        while True:
            try:
                part, ended = await self._need_on(offset + len(got), size - len(got))
            except Answered as exc:
                if not (exc.response.status_code == 416 and self.total is None and got):
                    raise
                # (A file of a size not told, asked for past its end: it ended there.)
                with anyio.CancelScope(shield=True), contextlib.suppress(Exception):
                    await exc.response.aclose()
                break
            got += part
            if ended or len(got) >= size:
                break
            idle = 0 if part else idle + 1
            if idle > 1 or self.single:
                raise httpx.RemoteProtocolError("the add-on's answer ended before its end")
        return bytes(got)

    async def _need_on(self, offset: int, size: int) -> tuple[bytes, bool]:
        """What the answer open for a plan gives of a span (``need``), and whether the
        file ends there."""
        found = self._held(offset, size)
        if found is not None:
            return found, self.total is not None and offset + len(found) >= self.total
        body = self._open
        if body is None or not self._keeping:
            # No answer is open for the plan (its first part came by none): this span, and
            # what the plan asks for next, by a request of their own.
            await self._replace(
                await self._asked(f"bytes={offset}-{offset + max(size, HEAD_FETCH) - 1}", offset),
                keeping=True,
            )
            await self._pass_to(offset)
        elif offset < self._kept_at:
            return await self._aside(offset, size), True  # (all of it there is)
        elif offset > body.at or not body.live or self._ends_before(body, offset):
            await self._ahead(body, offset)
        body = self._open
        assert body is not None
        after: list[_Body] = []
        if (
            body.end is not None
            and body.live
            and offset + size > body.end
            and (self.total is None or body.end < self.total)
            and self._may_race()
        ):
            # The open answer says it ends before the span does (a first part asked for
            # in a bounded range, an index larger than that): what follows it is asked
            # for now, beside the reading - not once the reading is done.
            failure: list[Exception] = []
            taken = False
            try:
                async with anyio.create_task_group() as both:
                    both.start_soon(self._following, body.end, after)
                    try:
                        await self._fill(body, offset + size)
                    except Exception as exc:  # (raised below: not as the group's)
                        failure.append(exc)
                        both.cancel_scope.cancel()
                if failure:
                    raise failure[0]
                if after:
                    kept_to = self._kept_at + len(self._kept)
                    joins = self._kept_at <= offset and kept_to == after[0].at
                    if not body.live and joins:
                        # The span's first part from the answer that ended, its rest
                        # from the one that follows it.
                        begun = bytes(self._kept[offset - self._kept_at :])
                        taken = True
                        await self._replace(after[0], keeping=True)
                        self.moved = True
                        await self._fill(after[0], offset + size)
                        have = begun + bytes(self._kept[: size - len(begun)])
                        return have, self._at_end(after[0])
            finally:
                # (An answer asked for beside the reading and not taken - not where the
                # first one ended, or the request was given up meanwhile - is closed.)
                if not taken:
                    with anyio.CancelScope(shield=True):
                        for there in after:
                            await there.close()
        else:
            await self._fill(body, offset + size)
        body = self._open
        assert body is not None
        found = self._held(offset, size)
        if found is not None:
            return found, self.total is not None and offset + len(found) >= self.total
        at = max(0, offset - self._kept_at)
        have = bytes(self._kept[at : at + size])
        return have, self._at_end(body)

    def _at_end(self, body: _Body) -> bool:
        """Whether the answer read for a plan ended where the file does."""
        reached = self._kept_at + len(self._kept)
        if self.total is not None:
            return reached >= self.total
        return body.end is None  # (an answer of no stated length ended: the file's end)

    async def _fill(self, body: _Body, end: int) -> None:
        """The open answer read on up to ``end`` (or its own end), what it sends kept."""
        while body.at < end:
            if len(self._kept) > HEAD_LIMIT + SKIP_BYTES:
                raise TooLarge
            if not await self._more():
                break

    async def _following(self, at: int, found: list[_Body]) -> None:
        """What follows the open answer from ``at`` on, asked for by an opening that is
        free at once: its answer (none: asked for when the open one has ended)."""
        try:
            found.append(await self._asked(f"bytes={at}-", at, spare=True))
        except Answered as exc:
            with anyio.CancelScope(shield=True), contextlib.suppress(Exception):
                await exc.response.aclose()
        except Exception:  # (not to be had so: asked for in turn)
            return

    @staticmethod
    def _ends_before(body: _Body, offset: int) -> bool:
        return body.end is not None and offset >= body.end

    async def _ahead(self, body: _Body, offset: int) -> None:
        """The open answer is brought to ``offset``, ahead of it, for a plan: read past
        (what was kept before stays), or left for an answer that starts there."""
        if self._kept:
            self._spans.append((self._kept_at, bytes(self._kept)))
            self._kept = bytearray()
        gap = offset - body.at
        there = body.live and not self._ends_before(body, offset)
        span = f"bytes={offset}-"
        self._keeping = False
        if there and (gap <= RACE_BYTES or self.single or (self.rangeless and body.whole)):
            await self._past(body, offset)
        elif there and self._may_race():
            winner = await self._reach(body, offset, span)
            if winner is None:
                raise httpx.RemoteProtocolError("the add-on's answer ended before its end")
            if winner is not body:
                self.moved = True
                await self._replace(winner, keeping=True, keep_old=True)
        elif there and gap <= self._skip:
            await self._past(body, offset)
        elif not self.single:
            self.moved = True
            fresh = await self._asked(span, offset)
            await self._replace(fresh, keeping=True, keep_old=True)
            await self._past(fresh, offset)
        opened = self._open
        assert opened is not None
        self._kept, self._kept_at, self._keeping = bytearray(), opened.at, True

    async def _pass_to(self, offset: int) -> None:
        """The open answer read past up to ``offset``, nothing of it kept."""
        body = self._open
        assert body is not None
        self._keeping = False
        await self._past(body, offset)
        self._kept, self._kept_at, self._keeping = bytearray(), body.at, True

    async def _aside(self, offset: int, size: int, *, ranged: bool = False) -> bytes:
        """A span the open answer does not give, by a request of its own (and one more
        for what is missing whenever its answer ends before the span does, as long as
        each brings more). The open answer stays as it is. ``ranged``: only as a range -
        the whole file sent for it is not read (``_Unranged``)."""
        data = bytearray()
        idle = 0
        while len(data) < size:
            at = offset + len(data)
            body = await self._asked(f"bytes={at}-{offset + size - 1}", at)
            before = len(data)
            try:
                if ranged and body.whole and at > 0:
                    raise _Unranged
                while body.at < offset + size:
                    chunk = await body.more()
                    if not chunk:
                        break
                    data += chunk[max(0, at - (body.at - len(chunk))) :]
            finally:
                await body.close()
            if self.total is not None and offset + len(data) >= self.total:
                break  # (the file's end)
            idle = 0 if len(data) > before else idle + 1
            if idle > 1 or (body.whole and len(data) < size):
                raise httpx.RemoteProtocolError("the add-on's answer ended before its end")
        found = bytes(data[:size])
        self._spans.append((offset, found))
        return found

    async def aside(self, offset: int, size: int) -> bytes | None:
        """A span of the file (to its end at most) that the answer needs whole before
        its headers - a file's last part, which is written anew - read into memory:
        from what was read, else by a request of its own. None: not to be had so - the
        add-on gives no part of the file by itself (it ignores ranges, or the request
        reads one answer alone), and the span comes when the file's bytes get there."""
        if size > HEAD_LIMIT:
            raise TooLarge
        found = self._held(offset, size)
        if found is not None:
            return found
        if self.single or self.rangeless:
            return None
        try:
            return await self._aside(offset, size, ranged=True)
        except _Unranged:
            return None

    async def peek(self, done: Callable[[bytes], bool], limit: int) -> tuple[bytes, bool]:
        """The file's first bytes as the add-on sent them, read on until ``done`` says they
        are enough (``limit`` at most; ``fronting`` said so before) - for the checks of the
        source's own audio (its length, its format), which no rewritten tag is to decide.
        With them, whether there is nothing to decide on: the file, or what this request
        reads of it from its start, ended within them. (False with too few bytes: the
        request went on further on, past a large tag - there is no more to come.)"""
        try:
            while not done(bytes(self._front)) and len(self._front) < limit:
                body = self._open
                if (
                    body is None
                    or not self._keeping
                    or body.at > len(self._front)
                    or self._front_limit < limit
                ):
                    return bytes(self._front), not (self.moved or self._dropped)
                if not await self._more():
                    return bytes(self._front), True
            return bytes(self._front), False
        finally:
            self._front_limit = self._head_wanted if self.on_head is not None else 0

    def _whole(self) -> _Body | None:
        """The request's own answer from the file's start, when all it sent so far is at
        hand in order: the one open, or the one left where a plan went on further on."""
        for body in (self._own, None if self.moved else self._open):
            if body is None or body.start or body.wanted or not body.live:
                continue
            if body.at <= len(self._front):
                return body
            if body is self._open and not self._dropped and not self._kept_at and not self._spans:
                return body  # (nothing of it was read past: what was kept is all of it)
        return None

    @property
    def replayable(self) -> bool:
        """Whether the request's own answer can still be passed on as the add-on sent it
        (``replay``): nothing of it was read past without being kept."""
        return self._whole() is not None

    def raw(self) -> AsyncIterator[bytes] | None:
        """The add-on's own answer whole - a file sent from its start to its end - as it
        sent it: its first bytes as they were read, then the rest of the same answer. For
        a request that turns out to need the add-on's file itself (audio handed on to be
        converted), in place of the answer in final form: nothing is asked again. None:
        not to be had so (its first bytes were not all kept in order, or it does not go
        to the file's end)."""
        body = self._whole()
        if body is None or (self.total is not None and body.end != self.total):
            return None
        return self.replay()

    async def replay(self) -> AsyncIterator[bytes]:
        """The request's own answer whole, as the add-on sent it: what was read of it,
        then the rest (for an answer served as it is after all; ``replayable``)."""
        body = self._whole()
        if body is None:
            raise httpx.RemoteProtocolError(
                "the add-on's answer cannot be passed on from its start"
            )
        first = bytes(self._front) if body.at <= len(self._front) else bytes(self._kept)
        self._keeping, self._kept, self._spans = False, bytearray(), []
        at = body.start + len(first)
        if first:
            yield first
        while True:
            start = body.at
            data = await body.more()
            if not data:
                if body.dead:  # (a read of it was given up: no end of it)
                    raise httpx.RemoteProtocolError("the add-on's answer ended before its end")
                return
            data = data[max(0, at - start) :]  # (what was read once already)
            at = max(at, body.at)
            if data:
                yield data

    # --- for a body --------------------------------------------------------------------

    def _memory(self, start: int) -> int:
        """How far the file's bytes from ``start`` are in memory."""
        at = start
        while True:
            if self._kept_at <= at < self._kept_at + len(self._kept):
                at = self._kept_at + len(self._kept)
                continue
            end = next((s + len(d) for s, d in self._spans if s <= at < s + len(d)), None)
            if end is None:
                return at
            at = end

    def _serves(self, body: _Body, at: int, end: int | None, reach: int) -> bool:
        """Whether ``body`` gives the file's bytes from ``at`` to ``end`` (None: its end):
        ``at`` within ``reach`` of where it is, and no end of its own before ``end``."""
        if self.single or (self.rangeless and body.whole):
            reach = 2**62  # (its one answer, however far it is to read)
        if not body.live or not body.at <= at <= max(body.at + reach, body.wanted):
            return False
        if body.end is None:
            return True  # (to the file's end, wherever that is)
        if end is None:
            return self.total is not None and body.end >= self.total
        return body.end >= end

    def _begins(self, body: _Body, at: int, reach: int) -> bool:
        """Whether ``body`` gives the file's bytes from ``at`` as far as the add-on gives
        them to one request: it was answered with less than was asked (``capped``), and
        a request made now would be too - what is missing follows it (``stream``)."""
        if not body.capped or not body.live or body.end is None:
            return False
        return body.at <= at < body.end and at - body.at <= reach

    def at_hand(self, start: int, end: int | None) -> bool:
        """Whether the file's bytes from ``start`` to ``end`` (None: its end) come from
        memory and the answer that is open, as they are now: no other answer is needed
        for them."""
        at = self._memory(start)
        if end is not None and at >= end:
            return True
        if end is None and self.total is not None and at >= self.total:
            return True
        body = self._open
        return body is not None and self._serves(body, at, end, RACE_BYTES)

    async def cover(self, start: int, end: int | None, *, front: bool = False) -> None:
        """Before the answer's headers: the file's bytes from ``start`` on come from
        memory and from one answer that is open - the open one when it serves, else the
        spare one, else one asked for now; with more than ``RACE_BYTES`` to read past, a
        request for the place is made beside the reading (``_reach``). ``front``: the
        file's first bytes are wanted too (``peek``) - with nothing read yet, it is asked
        for from its start. That answer holds the bytes up to ``end`` (None: the file's
        end), or as many of them as the add-on gives to one request: what is missing
        then is asked for when its bytes are through (``stream``). Raises ``Answered``,
        ``Changed``."""
        if front and self._open is None and not self._spans:
            await self.drop_spare()
            span = f"bytes=0-{'' if end is None else end - 1}"
            await self._replace(await self._asked(span, 0), keeping=True)
            return
        at = self._memory(start)
        if end is not None and at >= end:
            await self.drop_spare()
            return
        if end is None and self.total is not None and at >= self.total:
            await self.drop_spare()
            return
        span = f"bytes={at}-{'' if end is None else end - 1}"
        body = self._open
        if body is not None and (
            self._serves(body, at, end, SKIP_BYTES) or self._begins(body, at, SKIP_BYTES)
        ):
            await self.drop_spare()
            if at - body.at > RACE_BYTES and self._may_race():
                winner = await self._reach(body, at, span)
                if winner is not None and winner is not body:
                    # (The request's own answer from the file's start stays to be had as
                    # the add-on sent it, where it was left: ``raw``.)
                    await self._replace(winner, keeping=False, keep_old=True)
                    return
                if winner is None:
                    raise httpx.RemoteProtocolError("the add-on's answer ended before its end")
            return
        if self.single:
            raise Changed("the add-on's one answer does not hold the range")
        if self._speculation is not None:
            await self.drop_spare()  # (not there yet: the span is asked for exactly)
        spare, self._spare = self._spare, None
        if spare is not None and await self._use_spare(spare, at, end, span):
            return
        await self._replace(None, keeping=False, keep_old=True)
        await self._replace(await self._asked(span, at), keeping=False)

    async def _use_spare(self, spare: _Body, at: int, end: int | None, span: str) -> bool:
        """Whether the spare answer (``spare``, taken from where it waited) serves the
        file's bytes from ``at`` - then it is the open answer. Whatever does not become
        it is closed, its opening at the add-on given back: also when the request is
        given up meanwhile (nothing else holds it)."""
        # (A whole file sent for a range is read past whatever it takes, as an answer
        # asked for now would be. Told to be the file's by the tag it says itself: never
        # by a tag of its own that the first part's answer did not have, nor by having
        # been asked by that tag.)
        reach = 2**62 if spare.whole else DISCARD_BYTES
        usable = (
            self.tag is not None
            and spare.tag == self.tag
            and self._fits(spare) is None
            and (self._serves(spare, at, end, reach) or self._begins(spare, at, reach))
        )
        held: list[_Body] = [spare]
        try:
            if not usable:
                return False
            spare.wanted = at
            if at - spare.at > RACE_BYTES and not spare.whole and self._may_race():
                winner = await self._reach(spare, at, span)
                if winner is None:
                    return False
                held.append(winner)
                spare = winner
            self.total = spare.total if self.total is None else self.total
            await self._replace(spare, keeping=False, keep_old=True)
            return True
        finally:
            with anyio.CancelScope(shield=True):
                for body in held:
                    if body is not self._open:
                        await body.close()

    async def stream(self, start: int, end: int | None) -> AsyncIterator[bytes]:
        """The file's bytes ``start`` up to ``end`` (None: its end): from memory, then from
        the open answer (``cover`` saw to it). An answer that ends where it said it
        would, before them - the add-on gave less than was asked - is followed by a
        request for what is missing, by the same file's tag (the same link and size,
        for a file without one), as long as each brings more: the client gets the range
        it was promised. One that breaks off, or a file that is another one by then,
        ends the body short, as the add-on's own would."""
        own, self._own = self._own, None
        if own is not None:  # (the body is sent: the add-on's own answer is not wanted)
            await own.close()
        if end is None:
            end = self.total
        at = start
        idle = False
        while end is None or at < end:
            last = at + 2**62 if end is None else end
            if self._kept_at <= at < self._kept_at + len(self._kept):
                data = bytes(self._kept[at - self._kept_at : last - self._kept_at])
                at += len(data)
                yield data
                continue
            found = next(
                (d[at - s : last - s] for s, d in self._spans if s <= at < s + len(d)), None
            )
            if found:
                at += len(found)
                yield found
                continue
            body = self._open
            if body is None or body.at > at:
                raise httpx.RemoteProtocolError("the add-on's answer does not hold these bytes")
            # (Nothing more is kept: the body passes it on as it comes.)
            self._keeping, self._kept = False, bytearray()
            data = await self._more()
            if not data:
                if end is None and body.end is None and not body.dead:
                    return  # (a file of a size not told ends where its answer does)
                as_said = body.end is not None and body.at >= body.end and not body.dead
                if not as_said or idle or self.single or (self.rangeless and body.whole):
                    raise httpx.RemoteProtocolError("the add-on's answer ended before its end")
                idle = True
                try:
                    await self.open(at, None if end is None else end - 1)
                except Answered as exc:
                    with anyio.CancelScope(shield=True), contextlib.suppress(Exception):
                        await exc.response.aclose()
                    if exc.response.status_code == 416 and end is None:
                        return  # (a file of a size not told, asked for past its end)
                    status = exc.response.status_code
                    raise httpx.RemoteProtocolError(
                        f"the rest of the add-on's file was refused (HTTP {status})"
                    ) from None
                except Spent as exc:
                    raise httpx.RemoteProtocolError(str(exc)) from None
                except Changed as exc:
                    raise httpx.RemoteProtocolError(
                        f"the rest of the add-on's file is another file's ({exc})"
                    ) from None
                continue
            first = body.at - len(data)
            if body.at <= at:
                continue  # (read past)
            idle = False  # (it brought bytes of the span: what follows it may be asked for)
            data = data[at - first :]
            if end is not None and at + len(data) > end:
                body.back(data[end - at :])
                data = data[: end - at]
            at += len(data)
            yield data


class Formed(httpx.AsyncByteStream):
    """An answer's body in final form: bytes ``first`` to ``last`` of the plan's output
    (``last`` None: all of an output whose size is not known, from its start)."""

    def __init__(self, reads: Reads, plan: Plan, first: int, last: int | None) -> None:
        self._reads, self._plan, self._first, self._last = reads, plan, first, last

    async def _to_the_end(self) -> AsyncIterator[bytes]:
        """An output of a size not known: the plan's bytes, then the source to its end -
        an MP3's last 128 bytes held back until its end shows whether they are a tag."""
        plan, reads = self._plan, self._reads
        for piece in plan.pieces:
            if piece.data is not None:
                yield piece.data
                continue
            back = bytearray()
            async for chunk in reads.stream(piece.source, None):
                if plan.trailer is None:
                    yield chunk
                    continue
                back += chunk
                if len(back) > TRAILER:
                    out = bytes(back[:-TRAILER])
                    del back[:-TRAILER]
                    yield out
            if back:
                last = bytes(back)
                yield last if plan.trailer is None else trailed(last, plan.trailer)

    async def _pieces(self) -> AsyncIterator[bytes]:
        plan, reads = self._plan, self._reads
        assert self._last is not None
        for piece in plan.spans(self._first, self._last):
            assert piece.size is not None
            if piece.data is not None:
                yield piece.data
            elif piece.swap is not None:
                last = bytearray()
                async for chunk in reads.stream(piece.source, piece.source + TRAILER):
                    last += chunk
                out = trailed(bytes(last), piece.swap)
                yield out[piece.skip : piece.skip + piece.size]
            elif plan.tail is not None and piece.at >= plan.tail:
                ending = plan.ending()
                if ending is None:
                    tail = bytearray()
                    async for chunk in reads.stream(plan.tail, plan.source_total):
                        tail += chunk
                    ending = plan.ending(bytes(tail))
                    assert ending is not None
                at = piece.at - plan.tail
                yield ending[at : at + piece.size]
            else:
                async for chunk in reads.stream(piece.source, piece.source + piece.size):
                    yield chunk

    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            body = self._to_the_end() if self._last is None else self._pieces()
            async for chunk in body:
                if chunk:
                    yield chunk
        finally:
            with anyio.CancelScope(shield=True):
                await self._reads.aclose()

    async def aclose(self) -> None:
        await self._reads.aclose()


class Raw(httpx.AsyncByteStream):
    """An add-on's answer as it is, after a plan read its first bytes (``limit``: only so
    many of its bytes - the range the client asked for, when more was asked of the add-on
    for the plan)."""

    def __init__(self, reads: Reads, limit: int | None = None) -> None:
        self._reads, self._limit = reads, limit

    async def __aiter__(self) -> AsyncIterator[bytes]:
        left = self._limit
        try:
            async for chunk in self._reads.replay():
                if left is not None:
                    chunk = chunk[:left]
                    left -= len(chunk)
                if chunk:
                    yield chunk
                if left == 0:
                    return
        finally:
            with anyio.CancelScope(shield=True):
                await self._reads.aclose()

    async def aclose(self) -> None:
        await self._reads.aclose()


def needed(plan: Plan, first: int, last: int | None) -> tuple[int, int | None] | None:
    """The source's span that bytes ``first`` to ``last`` of the output are made of
    (``last`` None: all of an output whose size is not known): where it starts, and where
    it ends (None: the source's end - also for a tail not made yet, which takes all of the
    source's). None: none of the source (the plan's own bytes)."""
    if last is None or plan.total is None:
        start = next((p.source for p in plan.pieces if p.data is None), None)
        return None if start is None else (start, None)
    begin: int | None = None
    end = 0
    for piece in plan.spans(first, last):
        assert piece.size is not None
        if piece.data is not None:
            continue
        if piece.swap is not None:
            here, stop = piece.source, piece.source + TRAILER
        elif plan.tail is not None and piece.at >= plan.tail:
            if plan.ending() is not None:
                continue
            assert plan.source_total is not None
            here, stop = plan.tail, plan.source_total
        else:
            here, stop = piece.source, piece.source + piece.size
        begin = here if begin is None else min(begin, here)
        end = max(end, stop)
    if begin is None:
        return None
    assert plan.source_total is not None
    return begin, None if end >= plan.source_total else end

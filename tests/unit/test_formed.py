"""An answer in final form read from an add-on's file (``delivery/formed.py``): a range of
the output asks the add-on only for the spans of its file it maps to, and gives the same
bytes as the whole output cut to that range - across the tags Shijhon wrote, the file's own
that go, and an index after the audio. Every answer it reads is held to the file its first
one was of; the first one it needs is open before the client's headers go out, and what
an add-on holds back of a span it was asked for is asked for again, piece after piece."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import anyio
import httpx
import pytest

from shijhon.delivery import finalform, formed, pacing
from shijhon.delivery.finalform import Plan, Recipe
from shijhon.delivery.formed import Formed, Reads
from shijhon.delivery.length import PEEK_BYTES, complete
from tests.harness.audio_forms import audio_form

pytestmark = pytest.mark.anyio

RECIPE = Recipe(json.dumps({"title": ["Tone One"], "artist": ["Tone Maker"], "tracknumber": ["1"]}))
Answer = Callable[[httpx.Request, int], httpx.Response | None]


class Chunks(httpx.AsyncByteStream):
    """A body as an add-on sends it: in pieces (``served``: how much of it was read)."""

    def __init__(self, data: bytes, size: int = 16384, delay: float = 0.0) -> None:
        self.data, self.size, self.delay = data, size, delay
        self.served = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for at in range(0, len(self.data), self.size):
            if self.delay:
                await anyio.sleep(self.delay)
            chunk = self.data[at : at + self.size]
            self.served += len(chunk)
            yield chunk


class Origin:
    """A file at an add-on, asked by ranges; every request is noted (``asked``: its range;
    ``matched``: the tag it was asked by). ``answer``: what a request gets instead, when
    it returns one."""

    def __init__(
        self,
        data: bytes,
        *,
        ranges: bool = True,
        etag: str | None = '"origin-1"',
        length: bool = True,
        chunk: int = 16384,
        chunk_delay: float = 0.0,
        wait: float = 0.0,
    ) -> None:
        self.data, self.ranges, self.etag, self.length = data, ranges, etag, length
        self.chunk, self.chunk_delay = chunk, chunk_delay
        self.wait = wait  # how long a request after the first waits for its answer
        self.asked: list[str | None] = []
        self.matched: list[str | None] = []
        self.bodies: list[Chunks] = []
        self.answer: Answer | None = None
        self.free = True  # (an opening for a request that never waits)
        self.read_before: list[int] = []
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self._answer))

    def _body(self, data: bytes) -> Chunks:
        body = Chunks(data, self.chunk, self.chunk_delay)
        self.bodies.append(body)
        return body

    def _answer(self, request: httpx.Request) -> httpx.Response:
        wanted = request.headers.get("range")
        self.asked.append(wanted)
        self.matched.append(request.headers.get("if-match"))
        if self.answer is not None:
            given = self.answer(request, len(self.asked))
            if given is not None:
                return given
        named = request.headers.get("if-match")
        if named and self.etag and named != self.etag:
            return httpx.Response(412)
        headers = {"content-type": "audio/test"}
        if self.etag:
            headers["etag"] = self.etag
        total = len(self.data)
        if not wanted or not self.ranges:
            if self.length:
                headers["content-length"] = str(total)
            return httpx.Response(200, headers=headers, stream=self._body(self.data))
        first, _, last = wanted.removeprefix("bytes=").partition("-")
        if not first:  # (its last so many bytes)
            start, end = max(0, total - int(last)), total - 1
        else:
            start = int(first)
            end = min(int(last), total - 1) if last else total - 1
        if start >= total:
            return httpx.Response(416, headers={"content-range": f"bytes */{total}"})
        size = str(total) if self.length else "*"
        headers["content-range"] = f"bytes {start}-{end}/{size}"
        return httpx.Response(206, headers=headers, stream=self._body(self.data[start : end + 1]))

    async def ask(
        self,
        span: str | None,
        tag: str | None,
        *,
        spare: bool = False,
        admitted: Callable[[], None] | None = None,
    ) -> tuple[httpx.Response, Callable[[], None] | None]:
        if spare and not self.free:
            raise formed.NoOpening
        if admitted is not None:
            admitted()
        # (How much of the first answer had been read when this one was asked for.)
        self.read_before.append(self.bodies[0].served if self.bodies else 0)
        await anyio.lowlevel.checkpoint()  # (as a request over a network lets others run)
        if self.wait and self.asked:
            await anyio.sleep(self.wait)
        headers = {}
        if span is not None:
            headers["range"] = span
        if tag:
            headers["if-match"] = tag
        request = self.client.build_request("GET", "https://cdn.test/audio", headers=headers)
        return await self.client.send(request, stream=True), None


def part(data: bytes, start: int, **headers: str) -> httpx.Response:
    """An add-on's answer with ``data`` from ``start`` on, as a range of it."""
    told = {"content-range": f"bytes {start}-{len(data) - 1}/{len(data)}", **headers}
    return httpx.Response(206, headers=told, stream=Chunks(data[start:]))


async def plan_of(reads: Reads, total: int | None, recipe: Recipe = RECIPE) -> Plan:
    steps = finalform.planning(total, recipe)
    try:
        need = next(steps)
        while True:
            if need == finalform.SILENT:
                need = steps.send(b"")
            elif need[0] == finalform.SKIPPED:
                reads.note_skipped(need[1])
                need = steps.send(b"")
            else:
                need = steps.send(await reads.need(*need))
    except StopIteration as done:
        plan: Plan = done.value
        return plan


async def sent(reads: Reads, plan: Plan, first: int, last: int | None) -> bytes:
    out = bytearray()
    stream = Formed(reads, plan, first, last)
    async for chunk in stream:
        out += chunk
    await stream.aclose()
    return bytes(out)


async def body(reads: Reads, plan: Plan, first: int, last: int | None) -> bytes:
    """The answer's body as playback makes it: every span it needs is open first."""
    want = formed.needed(plan, first, last)
    if want is not None:
        await reads.cover(*want)
    return await sent(reads, plan, first, last)


def planned(source: bytes, recipe: Recipe = RECIPE) -> Plan:
    return finalform.run(
        finalform.planning(len(source), recipe), lambda offset, size: source[offset : offset + size]
    )


def expected(name: str) -> tuple[bytes, Plan, bytes, int]:
    """A fixture: its bytes, its plan, its output, and the output's size."""
    source = audio_form(name).read_bytes()
    plan = planned(source)
    assert plan.total is not None
    return source, plan, finalform.whole(plan, source), plan.total


async def from_the_start(origin: Origin, span: str | None = None) -> Reads:
    reads = Reads(origin.ask)
    response, began = await origin.ask(span, None)
    await reads.adopt(response, began)
    return reads


def with_cover(name: str = "mp3_plain", size: int = 4096 * 256, seconds: float = 3) -> bytes:
    """An MP3 with a tag of its own of ``size`` bytes (a cover) before its audio."""
    source = audio_form(name, seconds=seconds).read_bytes()
    cover = (bytes(range(256)) * (size // 256 + 1))[:size]
    header = b"ID3\x04\x00\x00" + bytes(
        [(size >> 21) & 0x7F, (size >> 14) & 0x7F, (size >> 7) & 0x7F, size & 0x7F]
    )
    return header + cover + source


@pytest.mark.parametrize("name", ["mp3_id3", "flac_pic", "m4a_aac_fast", "opus", "vorbis"])
async def test_a_request_from_the_start_plans_off_its_own_answer(name: str) -> None:
    source, _, output, total = expected(name)
    origin = Origin(source)
    reads = await from_the_start(origin)
    plan = await plan_of(reads, len(source))
    assert await body(reads, plan, 0, total - 1) == output
    assert origin.asked == [None]  # (one request: the plan read its first bytes off it)


@pytest.mark.parametrize(
    "name", ["mp3_id3", "flac_pad", "m4a_aac_fast", "m4a_aac_end", "opus", "vorbis"]
)
async def test_a_request_that_starts_further_on_asks_for_the_head_first(name: str) -> None:
    source, _, output, total = expected(name)
    origin = Origin(source)
    reads = Reads(origin.ask)
    plan = await plan_of(reads, len(source))
    assert origin.asked == [f"bytes=0-{formed.HEAD_FETCH - 1}"]
    middle = total // 2
    assert await body(reads, plan, middle, total - 1) == output[middle:]
    # The head, then the one span the range maps to (none more: a small file's head is
    # all of it) - asked by the tag the head's answer gave.
    assert len(origin.asked) == (2 if len(source) > formed.HEAD_FETCH else 1)
    assert origin.matched[1:] == ['"origin-1"'] * (len(origin.asked) - 1)


@pytest.mark.parametrize(
    "name",
    ["mp3_id3", "mp3_id3v1", "flac_pic", "m4a_aac_fast", "m4a_aac_end", "m4a_alac_end", "vorbis"],
)
async def test_ranges_across_the_spans_shijhon_wrote(name: str) -> None:
    source, plan, output, total = expected(name)
    start, end = plan.space
    spans = [
        (0, 1),
        (0, end + 100),
        (max(0, start - 3), min(total - 1, start + 3)),
        (end - 5, min(total - 1, end + 5)),
        (total - 9, total - 1),
        (total - 200, total - 60),
        (total // 3, total // 3 + 4999),
    ]
    if plan.tail is not None:
        spans += [(plan.tail - 10, plan.tail + 10), (plan.tail - 4096, total - 1)]
    for first, last in spans:
        origin = Origin(source)
        reads = Reads(origin.ask)
        made = await plan_of(reads, len(source))
        assert await body(reads, made, first, last) == output[first : last + 1], (first, last)
        assert len(origin.asked) <= 2, (first, last, origin.asked)


async def test_the_head_asked_for_first_is_read_only_as_far_as_the_plan_needs() -> None:
    source, _, output, total = expected("flac_pad")
    origin = Origin(source, chunk=1024)
    reads = Reads(origin.ask)
    await reads.begin()
    plan = await plan_of(reads, len(source))
    assert origin.asked == [f"bytes=0-{formed.HEAD_FETCH - 1}"]
    # (Its blocks' headers and first two blocks, and - past its padding - its audio's
    # first bytes.)
    assert origin.bodies[0].served <= finalform.audio_start(plan) + finalform.EVIDENCE + 1024
    middle = total // 2
    assert await body(reads, plan, middle, total - 1) == output[middle:]


async def test_only_the_plans_own_bytes_need_no_request() -> None:
    source, plan, output, _ = expected("mp3_plain")
    origin = Origin(source)
    reads = Reads(origin.ask)
    assert formed.needed(plan, 0, 9) is None
    assert await body(reads, plan, 0, 9) == output[:10]
    assert origin.asked == []


async def test_an_index_after_the_audio_is_made_once_and_then_needs_no_request() -> None:
    source, plan, output, total = expected("m4a_aac_end")
    assert plan.tail is not None
    origin = Origin(source)
    # The whole file by one request: the audio passes, then the index with the tags.
    reads = await from_the_start(origin)
    made = await plan_of(reads, len(source))
    assert made.tail is not None
    assert made.outcome.prepared is None  # (not known to carry the tags yet)
    assert await body(reads, made, 0, total - 1) == output
    assert origin.asked == [None]
    assert made.outcome.prepared is not None  # (its tail took them: told to the keep)
    # What a player asks next - the file's end - comes from what was made.
    again = Reads(origin.ask)
    assert formed.needed(made, made.tail, total - 1) is None
    assert await body(again, made, made.tail, total - 1) == output[made.tail :]
    assert origin.asked == [None]
    # A plan that has not seen the tail asks for all of the source's.
    fresh = Reads(origin.ask)
    cold_plan = await plan_of(fresh, len(source))
    assert formed.needed(cold_plan, total - 10, total - 1) == (cold_plan.tail, None)
    assert await body(fresh, cold_plan, total - 10, total - 1) == output[-10:]


async def test_a_large_tag_of_the_files_own_is_passed_over_by_a_request_of_its_own() -> None:
    """The audio after a file's own tag is reached by reading past the tag or by a request
    for where it starts, whichever has it first: the first byte does not wait for a cover
    that comes slowly, nor for a request that is answered slowly."""
    tagged = with_cover()
    size = len(tagged) - len(audio_form("mp3_plain").read_bytes()) - 10
    output = finalform.whole(planned(tagged), tagged)
    # A cover that comes slowly: the request for the audio is there first.
    origin = Origin(tagged, chunk_delay=0.002)
    reads = await from_the_start(origin, "bytes=0-")
    made = await plan_of(reads, len(tagged))
    assert reads.moved and origin.bodies[0].served < len(tagged) // 2
    assert await body(reads, made, 0, len(output) - 1) == output
    # (The audio, where it starts - by the tag the first answer gave.)
    assert origin.asked == ["bytes=0-", f"bytes={10 + size}-"]
    assert origin.matched == [None, '"origin-1"']
    # A request that is answered slowly: the cover has passed by then.
    origin = Origin(tagged, wait=0.5)
    reads = await from_the_start(origin, "bytes=0-")
    made = await plan_of(reads, len(tagged))
    assert not reads.moved
    assert await body(reads, made, 0, len(output) - 1) == output
    assert origin.bodies[0].served == len(tagged)
    # No opening is free at once for a second request beside the reading: a tag within
    # what is read past is read past, and nothing is asked.
    near = with_cover(size=200 * 1024)
    origin = Origin(near, chunk_delay=0.0005)
    origin.free = False
    reads = Reads(origin.ask, free=lambda: False)
    response, began = await origin.ask("bytes=0-", None)
    await reads.adopt(response, began)
    made = await plan_of(reads, len(near))
    assert await body(reads, made, 0, made.total - 1) == finalform.whole(planned(near), near)
    assert origin.asked == ["bytes=0-"]


def flac_with_cover(size: int) -> tuple[bytes, bytes, int]:
    """A FLAC file with a picture block of ``size`` bytes right after its stream
    information: the file, the same file without it, and where the picture ends."""
    plain = audio_form("flac_pad").read_bytes()
    cover = (bytes(range(256)) * (size // 256 + 1))[:size]
    picture = bytes([6]) + len(cover).to_bytes(3, "big") + cover
    return plain[:42] + picture + plain[42:], plain, 42 + len(picture)


async def test_a_large_cover_is_passed_over_and_the_file_is_the_same_without_it() -> None:
    """A FLAC file's picture block is not read: the plan asks for what follows it where
    that starts, and the audio comes with the same answer. The song's file is the one the
    add-on's file without the cover gives."""
    source, plain, after = flac_with_cover(4096 * 256)
    output = finalform.whole(planned(source), source)
    assert output == finalform.whole(planned(plain), plain)
    origin = Origin(source, chunk_delay=0.002)
    reads = await from_the_start(origin, "bytes=0-")
    made = await plan_of(reads, len(source))
    assert await body(reads, made, 0, len(output) - 1) == output
    assert origin.asked == ["bytes=0-", f"bytes={after}-"]


async def test_a_cover_an_origin_without_ranges_sends_is_read_past_not_kept() -> None:
    """An add-on that ignores ranges sends the cover whatever is asked: it is read past as
    it comes, and nothing of it stays in memory - what a plan holds is bounded whatever
    the file carries."""
    source, _, _ = flac_with_cover(8192 * 256)  # (two megabytes)
    output = finalform.whole(planned(source), source)
    origin = Origin(source, ranges=False)
    reads = await from_the_start(origin)
    made = await plan_of(reads, len(source))
    held = len(reads._kept) + sum(len(data) for _, data in reads._spans)
    assert held < 64 * 1024, held
    assert await body(reads, made, 0, len(output) - 1) == output


async def test_an_origin_without_ranges_is_read_from_its_start() -> None:
    source, _, output, total = expected("flac_pad")
    origin = Origin(source, ranges=False)
    reads = Reads(origin.ask)
    made = await plan_of(reads, len(source))
    middle = total // 2
    assert await body(reads, made, middle, total - 1) == output[middle:]


async def test_an_answer_that_is_no_audio_is_handed_back() -> None:
    source, _, _, _ = expected("flac_pad")
    origin = Origin(source)
    reads = Reads(origin.ask)
    with pytest.raises(formed.Answered) as refused:
        await reads.open(len(source) + 10, None)
    assert refused.value.response.status_code == 416
    await refused.value.response.aclose()


async def test_an_answer_served_as_it_is_starts_again_after_the_plan_read_it() -> None:
    source = audio_form("wav").read_bytes()
    origin = Origin(source)
    reads = await from_the_start(origin)
    with pytest.raises(finalform.Unplanned):
        await plan_of(reads, len(source))
    out = bytearray()
    async for chunk in formed.Raw(reads):
        out += chunk
    assert bytes(out) == source and origin.asked == [None]
    limited = await from_the_start(origin, "bytes=0-999")
    out = bytearray()
    async for chunk in formed.Raw(limited, 10):
        out += chunk
    assert bytes(out) == source[:10]


async def test_the_files_first_bytes_are_told_once_they_came() -> None:
    source, _, _, total = expected("flac_pad")
    origin = Origin(source)
    reads = Reads(origin.ask)
    told: list[bytes] = []
    reads.note_head(4096, told.append)
    response, _ = await origin.ask(None, None)
    await reads.adopt(response)
    plan = await plan_of(reads, len(source))
    await body(reads, plan, 0, total - 1)
    assert told == [source[:4096]]


# --- every answer is of one file ----------------------------------------------------------


def same_size_other_layout() -> tuple[bytes, bytes]:
    """Two files of one size, their audio at other offsets (another tag of their own)."""
    source = audio_form("mp3_id3", seconds=30).read_bytes()
    bare = audio_form("mp3_plain", seconds=30).read_bytes()
    other = with_cover(size=len(source) - len(bare) - 10, seconds=30)
    assert len(other) == len(source) and other != source
    assert len(source) > 2 * formed.HEAD_FETCH  # (more than a head's answer holds)
    return source, other


async def test_a_later_answer_of_another_file_is_refused() -> None:
    """The head tells the file's strong tag; the span asked for next is asked by it, and
    an answer that names another file is not joined to the first."""
    source, other = same_size_other_layout()
    # An add-on that honors the condition refuses by itself.
    origin = Origin(source)
    reads = Reads(origin.ask)
    plan = await plan_of(reads, len(source))
    assert plan.total is not None
    want = formed.needed(plan, plan.total - 5000, plan.total - 1)
    assert want is not None
    origin.data, origin.etag = other, '"origin-2"'
    with pytest.raises(formed.Answered) as refused:
        await reads.cover(*want)
    assert refused.value.response.status_code == 412 and origin.matched[-1] == '"origin-1"'
    await reads.aclose()
    # One that ignores it, and says which file it sent: told by the tag.
    origin = Origin(source)
    reads = Reads(origin.ask)
    plan = await plan_of(reads, len(source))
    origin.answer = lambda request, number: part(other, want[0], etag='"origin-2"')
    with pytest.raises(formed.Changed, match="representation"):
        await reads.cover(*want)
    await reads.aclose()


async def test_an_answer_that_names_no_file_is_taken_only_when_asked_by_the_tag() -> None:
    """A span asked for before the file's tag was known (beside the head) whose answer
    names no file: nothing says it is of the head's file - it is not used, and the span is
    asked for by the tag."""
    source, other = same_size_other_layout()
    origin = Origin(source)

    def nameless(request: httpx.Request, number: int) -> httpx.Response | None:
        wanted = request.headers.get("range", "")
        if wanted.startswith("bytes=0-") or request.headers.get("if-match"):
            return None
        return part(other, int(wanted.removeprefix("bytes=").split("-")[0]))

    origin.answer = nameless
    output = finalform.whole(planned(source), source)
    first = len(output) - 5000
    reads, plan = await cold(origin, first, None)
    assert await body(reads, plan, first, len(output) - 1) == output[first:]
    assert reads.requests == 3 and origin.matched[-1] == '"origin-1"'


async def test_an_encoded_or_resized_answer_is_refused() -> None:
    source, _, _, _ = expected("flac_pad")
    origin = Origin(source)
    reads = Reads(origin.ask)
    await plan_of(reads, len(source))
    tagged = {"etag": '"origin-1"'}
    origin.answer = lambda request, number: part(
        source, 6000, **tagged, **{"content-encoding": "gzip"}
    )
    with pytest.raises(formed.Changed, match="encoded"):
        await reads.open(6000, None)
    origin.answer = lambda request, number: part(source + b"x", 6000, **tagged)
    with pytest.raises(formed.Changed, match="size"):
        await reads.open(6000, None)
    origin.answer = lambda request, number: part(source, 6900, **tagged)
    with pytest.raises(formed.Changed, match="another part"):
        await reads.open(6000, None)
    await reads.aclose()


async def test_a_file_without_a_tag_is_told_by_its_link_and_size() -> None:
    """With no strong tag anywhere, the answers of one link and one size are one file: the
    defined fallback (as the answers held of a play are joined)."""
    source = audio_form("mp3_id3", seconds=30).read_bytes()
    output = finalform.whole(planned(source), source)
    origin = Origin(source, etag=None)
    reads = Reads(origin.ask)
    plan = await plan_of(reads, len(source))
    assert await body(reads, plan, len(output) - 5000, len(output) - 1) == output[-5000:]
    assert origin.matched == [None, None]


# --- before the headers --------------------------------------------------------------------


async def test_every_span_is_open_before_the_body_starts() -> None:
    """A range that reaches past the answer open for the plan: the rest is asked for
    before the answer's headers - never while its body is sent, where a refusal could only
    cut it short. (The add-on's refusal is the request's own answer then.)"""
    source = audio_form("mp3_id3", seconds=30).read_bytes()
    plan = planned(source)
    output = finalform.whole(plan, source)
    assert len(source) > formed.HEAD_FETCH + 60000
    first, last = 100000, formed.HEAD_FETCH + 50000
    origin = Origin(source)
    reads = Reads(origin.ask)
    made = await plan_of(reads, len(source))
    want = formed.needed(made, first, last)
    assert want is not None
    await reads.cover(*want)
    asked = list(origin.asked)
    assert len(asked) == 2  # (the head could not serve it to its end: asked for now)
    assert await sent(reads, made, first, last) == output[first : last + 1]
    assert origin.asked == asked  # (nothing was asked while the body was sent)

    # Refused: said before any header, with the add-on's answer to judge.
    origin = Origin(source)
    reads = Reads(origin.ask)
    made = await plan_of(reads, len(source))
    origin.answer = lambda request, number: (
        httpx.Response(429, headers={"retry-after": "7"}) if number > 1 else None
    )
    with pytest.raises(formed.Answered) as refused:
        await reads.cover(*want)
    assert refused.value.response.status_code == 429
    assert refused.value.response.headers["retry-after"] == "7"
    await refused.value.response.aclose()
    await reads.aclose()


# --- a span asked for beside the first part ------------------------------------------------


async def cold(
    origin: Origin, first: int, last: int | None, recipe: Recipe = RECIPE, **options: Any
) -> tuple[Reads, Plan]:
    """A request that starts further on in a file not planned yet, as playback opens it:
    the file's first part and - beside it - the source from where the range can start at
    the earliest."""
    reads = Reads(origin.ask, **options)
    start = max(0, first - finalform.added_bound(recipe))
    span = f"bytes={start}-{'' if last is None else last + formed.DISCARD_BYTES}"
    async with anyio.create_task_group() as group:
        await reads.begin(admitted=lambda: group.start_soon(reads.speculate, span, start))
        plan = await plan_of(reads, reads.total, recipe)
    return reads, plan


@pytest.mark.parametrize(
    "name", ["mp3_plain", "mp3_id3", "flac_pad", "flac_nopad", "m4a_aac_fast", "opus", "vorbis"]
)
async def test_a_cold_seek_is_served_by_the_span_asked_for_beside_the_head(name: str) -> None:
    source, _, output, total = expected(name)
    for first in (total // 2, total - 3000):
        origin = Origin(source)
        reads, plan = await cold(origin, first, None)
        assert await body(reads, plan, first, total - 1) == output[first:]
        # Two requests at once, and none after them.
        start = max(0, first - finalform.added_bound(RECIPE))
        assert sorted(map(str, origin.asked)) == sorted(
            [f"bytes=0-{formed.HEAD_FETCH - 1}", f"bytes={start}-"]
        )
        assert reads.requests == 2


async def test_a_cold_bounded_seek_is_cut_to_what_was_asked() -> None:
    source, _, output, total = expected("flac_pad")
    first, last = total // 2, total // 2 + 9999
    origin = Origin(source)
    reads, plan = await cold(origin, first, last)
    assert await body(reads, plan, first, last) == output[first : last + 1]
    assert reads.requests == 2


async def test_a_large_cover_between_makes_the_cold_seek_ask_exactly() -> None:
    """When the file's own tag is larger than may be read past, the span asked for beside
    the head starts too early to be of use: it is closed, and the span asked for exactly."""
    tagged = with_cover()
    output = finalform.whole(planned(tagged), tagged)
    first = len(output) - 20000
    origin = Origin(tagged)
    reads, plan = await cold(origin, first, None)
    want = formed.needed(plan, first, len(output) - 1)
    assert want is not None and not reads.spare_could(want[0])
    assert await body(reads, plan, first, len(output) - 1) == output[first:]
    # (The plan itself asked for the audio where it starts, past the cover - by the head's
    # tag -, and that answer serves the range too: one request after the head, as few as
    # can be when the file's own tag is that large.)
    audio = f"bytes={len(tagged) - len(audio_form('mp3_plain').read_bytes())}-"
    assert reads.requests == 3 and audio in origin.asked
    assert origin.matched[origin.asked.index(audio)] == '"origin-1"'


async def test_a_spare_answer_of_another_generation_is_not_used() -> None:
    """Both answers must be of one file before a header goes out: a spare answer with
    another tag - the file changed between the two requests - is dropped, and the span
    asked for by the head's tag (whose refusal then is the request's)."""
    source, other = same_size_other_layout()
    output = finalform.whole(planned(source), source)
    origin = Origin(source)

    def split(request: httpx.Request, number: int) -> httpx.Response | None:
        wanted = request.headers.get("range", "")
        if wanted.startswith("bytes=0-") or request.headers.get("if-match"):
            return None
        start = int(wanted.removeprefix("bytes=").split("-")[0])
        return part(other, start, etag='"origin-2"')

    origin.answer = split
    first = len(output) - 5000
    reads, plan = await cold(origin, first, None)
    assert await body(reads, plan, first, len(output) - 1) == output[first:]
    assert reads.requests == 3 and origin.matched[-1] == '"origin-1"'


async def test_a_refused_or_unranged_spare_answer() -> None:
    source = audio_form("flac_pad", seconds=30).read_bytes()
    output = finalform.whole(planned(source), source)
    total = len(output)
    first = total - 30000

    def beside(given: httpx.Response) -> Answer:
        def answer(request: httpx.Request, number: int) -> httpx.Response | None:
            wanted = request.headers.get("range", "")
            if not wanted.startswith("bytes=0-") and not request.headers.get("if-match"):
                return given
            return None

        return answer

    # Refused for too many requests: told, and the span asked for exactly.
    origin = Origin(source)
    told: list[int] = []
    origin.answer = beside(httpx.Response(429, headers={"retry-after": "3"}))
    reads, plan = await cold(origin, first, None, refused=lambda r: told.append(r.status_code))
    assert await body(reads, plan, first, total - 1) == output[first:]
    assert told == [429] and reads.requests == 3
    # Not there (416): no failure of the request's.
    origin = Origin(source)
    origin.answer = beside(httpx.Response(416, headers={"content-range": f"bytes */{len(source)}"}))
    reads, plan = await cold(origin, first, None)
    assert await body(reads, plan, first, total - 1) == output[first:]
    # An add-on that ignores ranges: its whole file serves, read past up to the range.
    origin = Origin(source, ranges=False)
    reads, plan = await cold(origin, first, None)
    want = formed.needed(plan, first, total - 1)
    assert want is not None
    await reads.cover(*want)
    # (The first part's own answer is the whole file: read on to the range - no further
    # request, each of which would bring the file from its start again.)
    assert reads.rangeless and reads.requests <= 2 and len(origin.asked) <= 2
    assert await sent(reads, plan, first, total - 1) == output[first:]


async def test_a_cold_request_for_the_last_bytes_asks_for_the_sources_last_bytes() -> None:
    """The output's last bytes are the source's last bytes (an MP3's, a FLAC file's): a
    suffix is asked of the add-on as one, beside the head."""
    source, _, output, total = expected("flac_pad")
    origin = Origin(source)
    reads = Reads(origin.ask)
    async with anyio.create_task_group() as group:
        await reads.begin(admitted=lambda: group.start_soon(reads.speculate, "bytes=-5000", None))
        plan = await plan_of(reads, len(source))
    assert await body(reads, plan, total - 5000, total - 1) == output[-5000:]
    assert reads.requests == 2 and "bytes=-5000" in origin.asked


# --- the source's own first bytes -----------------------------------------------------------


async def test_the_checks_read_the_sources_own_first_bytes() -> None:
    """What decides on the add-on's audio (its length, its format) reads the add-on's
    bytes as they came - whatever Shijhon writes in their place."""
    source, known, output, total = expected("mp3_id3")
    want = formed.needed(known, 0, total - 1)
    assert want is not None
    origin = Origin(source)
    reads = Reads(origin.ask)
    reads.fronting(PEEK_BYTES)
    response, began = await origin.ask(None, None)
    await reads.adopt(response, began)
    plan = await plan_of(reads, len(source))
    await reads.cover(*want, front=True)
    head, ended = await reads.peek(complete, PEEK_BYTES)
    assert complete(head) and not ended and source.startswith(head)
    assert await sent(reads, plan, 0, total - 1) == output and origin.asked == [None]

    # With a plan known already, the request still starts at the file's start.
    origin = Origin(source)
    reads = Reads(origin.ask)
    reads.fronting(PEEK_BYTES)
    await reads.cover(*want, front=True)
    head, ended = await reads.peek(complete, PEEK_BYTES)
    assert complete(head) and source.startswith(head) and origin.asked == ["bytes=0-"]
    assert await sent(reads, plan, 0, total - 1) == output and len(origin.asked) == 1

    # A tag of the file's own within what the checks read is read through, as before.
    tagged = with_cover(size=300 * 1024)
    origin = Origin(tagged)
    reads = Reads(origin.ask)
    reads.fronting(PEEK_BYTES)
    response, began = await origin.ask(None, None)
    await reads.adopt(response, began)
    plan = await plan_of(reads, len(tagged))
    head, ended = await reads.peek(complete, PEEK_BYTES)
    assert complete(head) and tagged.startswith(head) and origin.asked == [None]
    await reads.aclose()


# --- a file whose size is not told -----------------------------------------------------------


@pytest.mark.parametrize("name", ["mp3_id3", "mp3_id3v1", "flac_pic", "m4a_aac_fast", "opus"])
async def test_a_file_of_a_size_not_told_is_served_whole_in_final_form(name: str) -> None:
    source, _, output, _ = expected(name)
    origin = Origin(source, length=False)
    reads = await from_the_start(origin)
    assert reads.total is None
    plan = await plan_of(reads, None)
    assert plan.total is None
    assert await body(reads, plan, 0, None) == output
    assert origin.asked == [None]


# --- found by the second reviews --------------------------------------------------------------


def id3_before(audio: bytes, size: int) -> bytes:
    """``audio`` behind an ID3v2 tag of ``size`` bytes of its own."""
    header = b"ID3\x04\x00\x00" + bytes(
        [(size >> 21) & 0x7F, (size >> 14) & 0x7F, (size >> 7) & 0x7F, size & 0x7F]
    )
    return header + bytes(size) + audio


async def test_an_answer_whose_tag_was_read_past_is_still_passed_on_whole() -> None:
    """Raw ADTS AAC behind an ID3 tag is no file Shijhon writes tags into: the plan reads
    past the tag to find that out, and the answer is then served as the add-on sent it -
    from its first byte, tag and all, never from where the reading stopped."""
    source = id3_before(audio_form("adts").read_bytes(), 48_000)
    origin = Origin(source)
    reads = Reads(origin.ask)
    reads.fronting(PEEK_BYTES)  # (as a request from the start of a link not checked yet)
    response, began = await origin.ask(None, None)
    await reads.adopt(response, began)
    with pytest.raises(finalform.Unplanned):
        await plan_of(reads, len(source))
    assert reads.replayable
    sent_on = b"".join([chunk async for chunk in formed.Raw(reads)])
    assert sent_on == source and origin.asked == [None]
    # Without its first bytes at hand (a link whose audio was checked before), what was
    # read past is gone: said so, and the caller asks for the file anew - before any
    # header, never an answer that starts in its middle.
    origin = Origin(source)
    reads = await from_the_start(origin)
    with pytest.raises(finalform.Unplanned):
        await plan_of(reads, len(source))
    assert not reads.replayable
    with pytest.raises(httpx.RemoteProtocolError):
        async for _ in reads.replay():
            pass
    await reads.aclose()


async def test_a_first_part_without_a_tag_takes_no_tagged_answer_beside_it() -> None:
    """The file's first part names no file, and the span asked for beside it comes with a
    strong ETag - of another version of the same size, here. Nothing ties the two: the
    spare answer is not used, its tag is not taken for the file's, and a span asked for
    after it that comes with a tag ends the request (``Retagged``: begun again by that
    tag, in ``Deliverer._formed``) - never bytes of two files under one name."""
    source, other = same_size_other_layout()
    origin = Origin(source, etag=None)

    def split(request: httpx.Request, number: int) -> httpx.Response | None:
        wanted = request.headers.get("range", "")
        if wanted.startswith("bytes=0-"):
            return None
        return part(other, int(wanted.removeprefix("bytes=").split("-")[0]), etag='"revision-b"')

    origin.answer = split
    output = finalform.whole(planned(source), source)
    first = len(output) - 5000
    reads, plan = await cold(origin, first, first + 500)
    assert reads.tag is None and reads.tagless
    want = formed.needed(plan, first, first + 500)
    assert want is not None and not reads.spare_could(want[0])
    with pytest.raises(formed.Retagged) as retagged:
        await reads.cover(*want)
    assert retagged.value.tag == '"revision-b"'
    assert reads.tag is None  # (nothing of the request's changed by it)
    await reads.aclose()
    # Begun again by that tag, every answer has to say it itself: a first part that still
    # names no file is not taken for it.
    again = Reads(origin.ask, tag='"revision-b"', proven=True)
    with pytest.raises(formed.Changed, match="does not say which file"):
        await again.begin()
    await again.aclose()
    # A file that never has a tag stays one file by its link and size, as before.
    origin = Origin(source, etag=None)
    reads, plan = await cold(origin, first, first + 500)
    assert await body(reads, plan, first, first + 500) == output[first : first + 501]


async def test_the_span_beside_the_first_part_never_waits_and_makes_way() -> None:
    """The second request of a cold seek is made only by an opening that is free at once;
    and when a request the plan needs would wait for one, the spare answer - unread, its
    opening held - is given up first."""
    source = with_cover(seconds=30)
    output = finalform.whole(planned(source), source)
    first = len(output) - 20000
    # No opening free: not asked at all; the plan's requests, then the span exactly.
    origin = Origin(source)
    origin.free = False
    reads, plan = await cold(origin, first, None, free=lambda: False, waits=lambda: False)
    assert await body(reads, plan, first, len(output) - 1) == output[first:]
    assert all(
        asked is not None and not asked.startswith(f"bytes={first - 20000}")
        for asked in origin.asked
    )
    # One was free, and the spare answer has it; the plan then needs a request that would
    # wait: the spare one is closed before that request is made.
    origin = Origin(source, chunk_delay=0.002)
    waiting = [False]
    reads = Reads(origin.ask, free=lambda: False, waits=lambda: waiting[0])
    start = max(0, first - finalform.added_bound(RECIPE))
    origin.free = True
    async with anyio.create_task_group() as group:
        await reads.begin(
            admitted=lambda: group.start_soon(reads.speculate, f"bytes={start}-", start)
        )
        await anyio.sleep(0.01)
        assert reads._spare is not None
        spare = reads._spare
        waiting[0] = True
        plan = await plan_of(reads, reads.total)  # (it asks past the cover)
    assert reads._spare is None and spare.response.is_closed
    assert await body(reads, plan, first, len(output) - 1) == output[first:]


def capped(origin: Origin, cap: int) -> None:
    """``origin`` answers every range with ``cap`` bytes at most, and says so."""

    def answer(request: httpx.Request, number: int) -> httpx.Response | None:
        wanted = request.headers.get("range")
        named = request.headers.get("if-match")
        if not wanted or (named and named != origin.etag):
            return None
        first, _, last = wanted.removeprefix("bytes=").partition("-")
        total = len(origin.data)
        start = int(first)
        if start >= total:
            return None
        end = min(int(last) if last else total - 1, total - 1, start + cap - 1)
        headers = {"content-range": f"bytes {start}-{end}/{total}"}
        if origin.etag:
            headers["etag"] = origin.etag
        return httpx.Response(
            206, headers=headers, stream=origin._body(origin.data[start : end + 1])
        )

    origin.answer = answer


async def test_an_answer_that_holds_less_than_asked_is_followed_by_what_is_missing() -> None:
    """The add-on answers a request for a span with a shorter one, and says so (a server
    that caps ranges): the client still gets every byte of the range it asked for - what
    is missing is asked for when the answer's bytes are through, by the file's tag."""
    source, plan, output, total = expected("mp3_plain")
    origin = Origin(source)
    capped(origin, 3000)
    reads = Reads(origin.ask, tag='"origin-1"', total=len(source))
    first = plan.pieces[1].at + (10000 - plan.pieces[1].source)
    assert await body(reads, plan, first, first + 9999) == output[first : first + 10000]
    assert origin.asked == [
        "bytes=10000-19999", "bytes=13000-19999", "bytes=16000-19999", "bytes=19000-19999"
    ]  # fmt: skip
    assert origin.matched == ['"origin-1"'] * 4
    # The whole file, from its start, its plan read off the same answers.
    origin = Origin(source)
    capped(origin, 10_000)
    assert len(source) > 30_000
    reads = Reads(origin.ask)
    response, began = await origin.ask("bytes=0-", None)
    await reads.adopt(response, began, "bytes=0-")
    made = await plan_of(reads, len(source))
    assert await body(reads, made, 0, total - 1) == output
    starts = [str(span).removeprefix("bytes=").split("-")[0] for span in origin.asked]
    assert starts[:3] == ["0", "10000", "20000"]  # (each from where the last one ended)
    assert len(origin.asked) <= -(-len(source) // 10_000) + 1  # (its last 128 bytes apart)
    # A file without a tag: by the same link and the same size.
    origin = Origin(source, etag=None)
    capped(origin, 3000)
    reads = Reads(origin.ask)
    made = await plan_of(reads, len(source))
    assert await body(reads, made, first, first + 9999) == output[first : first + 10000]
    assert origin.matched[-1] is None


async def test_a_file_that_changed_before_what_is_missing_ends_the_body_short() -> None:
    """What follows a shorter answer is of the same file, or the body ends: never another
    file's bytes joined on."""
    source, plan, output, _ = expected("mp3_plain")
    origin = Origin(source)
    capped(origin, 3000)
    reads = Reads(origin.ask, tag='"origin-1"', total=len(source))
    first = plan.pieces[1].at + (10000 - plan.pieces[1].source)
    await reads.cover(10000, 20000)
    origin.etag = '"origin-2"'  # (the file is replaced: the next request is refused, 412)
    out = bytearray()
    with pytest.raises(httpx.RemoteProtocolError):
        async for chunk in Formed(reads, plan, first, first + 9999):
            out += chunk
    assert bytes(out) == output[first : first + 3000]


async def test_a_plan_is_read_over_as_many_answers_as_it_takes() -> None:
    """A file whose first part is larger than what the add-on gives to one request: the
    plan reads on by the next request, and the next - it does not take the file for one
    cut short (which would decide, for good, that it is served as it is)."""
    source = flac_with_block(200_000)
    output = finalform.whole(planned(source), source)
    origin = Origin(source)
    capped(origin, 50_000)
    reads = Reads(origin.ask, free=lambda: False)
    plan = await plan_of(reads, len(source))
    assert plan.kind == "flac" and plan.total == len(output)
    assert origin.asked[:4] == [
        f"bytes=0-{formed.HEAD_FETCH - 1}", "bytes=50000-", "bytes=100000-", "bytes=150000-"
    ]  # fmt: skip
    middle = len(output) - 20_000
    assert await body(reads, plan, middle, len(output) - 1) == output[middle:]
    # An answer that brings nothing more is no shorter file: the read fails.
    origin = Origin(source)

    def nothing_more(request: httpx.Request, number: int) -> httpx.Response | None:
        if number == 1:
            headers = {"content-range": f"bytes 0-999/{len(source)}", "etag": '"origin-1"'}
            return httpx.Response(206, headers=headers, stream=Chunks(source[:1000]))
        return httpx.Response(
            206,
            headers={"content-range": f"bytes 1000-1000/{len(source)}", "etag": '"origin-1"'},
            stream=Chunks(b""),
        )

    origin.answer = nothing_more
    reads = Reads(origin.ask, free=lambda: False)
    with pytest.raises(httpx.RemoteProtocolError):
        await plan_of(reads, len(source))
    await reads.aclose()


async def test_an_answer_whose_lengths_disagree_is_not_taken() -> None:
    """A partial answer that says what it holds two ways that disagree (its
    Content-Range, its Content-Length) is refused before anything is promised by it -
    also one asked for beside another."""
    source, _, _, _ = expected("mp3_plain")

    def torn(request: httpx.Request, number: int) -> httpx.Response | None:
        headers = {
            "content-range": f"bytes 10000-19999/{len(source)}",
            "content-length": "10",
            "etag": '"origin-1"',
        }
        return httpx.Response(206, headers=headers, stream=Chunks(source[10000:10010]))

    origin = Origin(source)
    origin.answer = torn
    reads = Reads(origin.ask, tag='"origin-1"', total=len(source))
    with pytest.raises(httpx.RemoteProtocolError):
        await reads.cover(10000, 15000)
    await reads.speculate("bytes=10000-", 10000)
    assert reads._spare is None
    await reads.aclose()
    # A part that does not fit the file it says it is of is no answer to read.
    origin = Origin(source)
    origin.answer = lambda request, number: httpx.Response(
        206, headers={"content-range": f"bytes 900-100/{len(source)}"}, stream=Chunks(b"")
    )
    reads = Reads(origin.ask)
    with pytest.raises(httpx.RemoteProtocolError):
        await reads.open(900, None)


def flac_with_block(size: int, name: str = "flac_pad", seconds: float = 3) -> bytes:
    """A FLAC file with a block of ``size`` bytes that stays in its first part (an
    application's block, which a plan reads whole)."""
    source = audio_form(name, seconds=seconds).read_bytes()
    assert source[:4] == b"fLaC" and not source[4] & 0x80  # (its stream information first)
    info = 4 + 4 + int.from_bytes(source[5:8], "big")
    data = (b"test" + bytes(range(256)) * (size // 256 + 1))[:size]
    return source[:info] + bytes([2]) + size.to_bytes(3, "big") + data + source[info:]


async def test_the_add_ons_own_answer_can_be_had_after_a_plan_went_on_past_a_cover() -> None:
    """A request from the file's start whose plan asked for the audio past a large tag
    by a second request: the first answer is left where it was, and - for audio that is
    handed on to be converted - gives the add-on's file as it sent it, with nothing asked
    again. What the checks of the audio read comes from what the plan read of it."""
    tagged = with_cover()
    origin = Origin(tagged, chunk_delay=0.002)
    reads = Reads(origin.ask)
    reads.fronting(PEEK_BYTES)
    response, began = await origin.ask(None, None)
    await reads.adopt(response, began)
    plan = await plan_of(reads, len(tagged))
    assert reads.moved and len(origin.asked) == 2
    head, ended = await reads.peek(complete, PEEK_BYTES)
    assert not complete(head) and not ended  # (its own first bytes do not reach its audio)
    assert plan.facts is not None and complete(plan.facts[0])
    assert plan.facts[1] == len(audio_form("mp3_plain").read_bytes())
    raw = reads.raw()
    assert raw is not None
    assert b"".join([chunk async for chunk in raw]) == tagged
    assert len(origin.asked) == 2
    await reads.aclose()


async def test_what_follows_a_bounded_first_part_is_asked_for_while_it_is_read() -> None:
    """A file whose first part is larger than what is asked for first: the plan needs all
    of it, the first answer says where it ends - and what follows is asked for at once,
    beside the reading, not once the first part has all come."""
    source = flac_with_block(formed.HEAD_FETCH + 100_000)
    output = finalform.whole(planned(source), source)
    origin = Origin(source, chunk_delay=0.002, wait=0.01)
    reads = Reads(origin.ask)
    await reads.begin()
    plan = await plan_of(reads, reads.total)
    assert origin.asked == [f"bytes=0-{formed.HEAD_FETCH - 1}", f"bytes={formed.HEAD_FETCH}-"]
    assert origin.read_before[1] < formed.HEAD_FETCH // 2  # (asked while the first was read)
    assert origin.matched[1] == '"origin-1"'
    first = len(output) - 30000
    assert await body(reads, plan, first, len(output) - 1) == output[first:]
    # No opening free at once: one after the other, as before.
    origin = Origin(source, chunk_delay=0.0005)
    origin.free = False
    reads = Reads(origin.ask, free=lambda: False)
    await reads.begin()
    plan = await plan_of(reads, reads.total)
    assert origin.read_before[1] == formed.HEAD_FETCH
    assert await body(reads, plan, first, len(output) - 1) == output[first:]


# --- what a request leaves behind when it is given up ------------------------------------


class Stalled(httpx.AsyncByteStream):
    """A body whose headers came and whose first byte never does."""

    async def __aiter__(self) -> AsyncIterator[bytes]:
        await anyio.sleep_forever()
        yield b""


class PacedOrigin:
    """A file at an add-on behind its limits (``pacing.AddonPace``), asked as playback
    asks: a request beside another takes an opening only when one is free at once. Every
    answer after the first has its headers and never a byte."""

    def __init__(self, data: bytes, openings: int = 2) -> None:
        self.data = data
        self.pace = pacing.AddonPace(pacing.Limits(0, 1, openings))
        self.responses: list[httpx.Response] = []
        self.answered = anyio.Event()

    async def ask(
        self,
        span: str | None,
        tag: str | None,
        *,
        spare: bool = False,
        admitted: Callable[[], None] | None = None,
    ) -> tuple[httpx.Response, Callable[[], None] | None]:
        if spare:
            began = self.pace.open_free()
            if began is None:
                raise formed.NoOpening
        else:
            began = await self.pace.open()
        first = int(span.removeprefix("bytes=").split("-")[0]) if span else 0
        total = len(self.data)
        headers = {"etag": '"origin-1"', "content-length": str(total - first)}
        if span:
            headers["content-range"] = f"bytes {first}-{total - 1}/{total}"
        response = httpx.Response(206 if span else 200, headers=headers, stream=Stalled())
        self.responses.append(response)
        if len(self.responses) > 1:
            self.answered.set()
        return response, began


async def given_up(origin: PacedOrigin, work: Callable[[], Awaitable[object]]) -> None:
    """``work`` is given up once the origin answered a second request with headers only."""
    async with anyio.create_task_group() as group:

        async def run() -> None:
            await work()

        group.start_soon(run)
        with anyio.fail_after(5):
            await origin.answered.wait()
        await anyio.lowlevel.checkpoint()
        group.cancel_scope.cancel()


async def test_a_race_given_up_before_its_first_byte_gives_its_opening_back() -> None:
    """A range is reached by reading on and, beside that, by a request for the place
    itself. The request is given up - its time ran out - when that second answer has its
    headers and no byte yet: the answer is closed, and its opening at the add-on is free
    again (nobody was handed it, so nobody else would close it)."""
    origin = PacedOrigin(bytes(400_000))
    reads = Reads(origin.ask, free=lambda: origin.pace.opening_free)
    response, began = await origin.ask(None, None)
    await reads.adopt(response, began)
    await given_up(origin, lambda: reads.cover(200_000, 220_000))
    await reads.aclose()
    assert len(origin.responses) == 2 and all(r.is_closed for r in origin.responses)
    assert origin.pace._opening == 0 and origin.pace.opening_free
    # The same for what follows a first part that ends before a plan's span does.
    origin = PacedOrigin(bytes(400_000))
    reads = Reads(origin.ask, free=lambda: origin.pace.opening_free)

    def bounded(response: httpx.Response) -> httpx.Response:
        headers = {"etag": '"origin-1"', "content-range": "bytes 0-999/400000"}
        return httpx.Response(206, headers=headers, stream=Stalled())

    first, began = await origin.ask("bytes=0-999", None)
    await reads.adopt(bounded(first), began, "bytes=0-999")
    await given_up(origin, lambda: reads.need(0, 5000))
    await reads.aclose()
    assert len(origin.responses) == 2 and origin.responses[1].is_closed
    assert origin.pace._opening == 0 and origin.pace.opening_free


async def test_an_answer_asked_for_beside_another_must_say_the_files_tag_itself() -> None:
    """A request made beside the first one - the spare answer, a race for a place further
    on - is sent with the file's tag once that is known; its answer is the file's only
    when it carries that tag itself. One that says none is not used: the span is asked
    for exactly."""
    source = audio_form("mp3_plain").read_bytes()
    origin = Origin(source)

    def untagged(request: httpx.Request, number: int) -> httpx.Response | None:
        wanted = request.headers.get("range", "")
        if number == 1 or not request.headers.get("if-match") or wanted.endswith("-20999"):
            return None
        start = int(wanted.removeprefix("bytes=").split("-")[0])
        headers = {"content-range": f"bytes {start}-{len(source) - 1}/{len(source)}"}
        return httpx.Response(206, headers=headers, stream=Chunks(source[start:]))

    origin.answer = untagged
    reads = Reads(origin.ask)
    await reads.begin(999)
    assert reads.tag == '"origin-1"'
    await reads.speculate("bytes=20000-", 20000)
    assert reads._spare is not None and reads._spare.tag is None
    assert origin.matched[-1] == '"origin-1"'  # (asked by the tag: not enough for it)
    await reads.cover(20000, 21000)
    assert origin.asked == ["bytes=0-999", "bytes=20000-", "bytes=20000-20999"]
    data = b"".join([chunk async for chunk in reads.stream(20000, 21000)])
    assert data == source[20000:21000]
    await reads.aclose()


async def test_a_range_the_first_part_holds_needs_no_other_answer() -> None:
    """The answer open for the file's first part holds the range asked for: it is at
    hand (the request waits for no spare answer), and ``cover`` uses it and gives the
    spare one up - also one whose headers have not come."""
    source = audio_form("mp3_plain", seconds=30).read_bytes()
    assert len(source) > 2 * formed.HEAD_FETCH
    origin = Origin(source, wait=0.3)
    reads = Reads(origin.ask)
    await reads.begin()
    assert reads.at_hand(20000, 20500) and not reads.at_hand(20000, None)
    assert not reads.at_hand(formed.HEAD_FETCH + 1, formed.HEAD_FETCH + 500)
    async with anyio.create_task_group() as group:
        group.start_soon(reads.speculate, "bytes=15000-", 15000)
        await anyio.lowlevel.checkpoint()
        await anyio.lowlevel.checkpoint()
        assert reads.speculating
        began = anyio.current_time()
        await reads.cover(20000, 20500)
        assert anyio.current_time() - began < 0.2 and not reads.speculating
    assert b"".join([c async for c in reads.stream(20000, 20500)]) == source[20000:20500]
    await reads.aclose()


async def test_the_add_ons_own_answer_stays_after_the_audio_was_asked_for_past_padding() -> None:
    """A FLAC file whose last block is a long padding: the audio past it is asked for by
    a second request, and the request's own answer - the whole file, from its start - is
    left where it was, still to be had as the add-on sent it (audio handed on to be
    converted is not asked for again)."""
    plain = audio_form("flac_pad", seconds=6).read_bytes()
    at = 4
    while not plain[at] & 0x80:
        at += 4 + int.from_bytes(plain[at + 1 : at + 4], "big")
    assert plain[at] & 0x7F == 1  # (its last block is its padding)
    old = int.from_bytes(plain[at + 1 : at + 4], "big")
    source = plain[: at + 1] + (180_000).to_bytes(3, "big") + bytes(180_000) + plain[at + 4 + old :]
    origin = Origin(source, chunk_delay=0.015)
    reads = Reads(origin.ask)
    reads.fronting(PEEK_BYTES)
    response, began = await origin.ask(None, None)
    await reads.adopt(response, began)
    plan = await plan_of(reads, len(source))
    assert plan.total is not None
    want = formed.needed(plan, 0, plan.total - 1)
    assert want is not None
    await reads.cover(*want, front=True)
    assert len(origin.asked) == 2  # (the audio, by a request for where it starts)
    raw = reads.raw()
    assert raw is not None
    assert b"".join([chunk async for chunk in raw]) == source
    assert len(origin.asked) == 2
    await reads.aclose()


async def test_a_last_part_written_anew_is_read_whole_by_a_request_of_its_own() -> None:
    """An M4A whose index comes last: an answer that has bytes of that index reads it
    whole first, by a request of its own - over as many answers as the add-on takes to
    give it -, and the open answer stays where it is. An add-on that sends the whole
    file for every range is not read through for it: the index is written when the
    file's bytes get there."""
    source, _, output, total = expected("m4a_aac_end")
    origin = Origin(source)
    capped(origin, 1000)
    reads = Reads(origin.ask)
    response, began = await origin.ask(None, None)
    await reads.adopt(response, began)
    plan = await plan_of(reads, len(source))
    assert plan.tail is not None and plan.ending() is None
    tail = await reads.aside(plan.tail, len(source) - plan.tail)
    assert tail == source[plan.tail :]
    assert origin.asked[1] == f"bytes={plan.tail}-{len(source) - 1}"
    assert len(origin.asked) == 1 + -(-len(tail) // 1000)  # (piece after piece)
    assert plan.ending(tail) is not None and plan.tagged is True
    asked = len(origin.asked)
    assert await body(reads, plan, 0, total - 1) == output
    assert len(origin.asked) == asked  # (nothing more: the audio from the answer open)
    # An add-on that ignores ranges.
    origin = Origin(source, ranges=False, chunk=1024)
    reads = Reads(origin.ask)
    response, began = await origin.ask(None, None)
    await reads.adopt(response, began)
    plan = await plan_of(reads, len(source))
    assert await reads.aside(plan.tail or 0, len(source) - (plan.tail or 0)) is None
    assert reads.rangeless and origin.bodies[1].served <= 2048
    assert await body(reads, plan, 0, total - 1) == output
    assert len(origin.asked) == 2


async def test_an_add_on_that_keeps_sending_the_same_short_part_ends_the_body() -> None:
    """What is asked for after a shorter answer must bring bytes of the span: an add-on
    that answers every request with the same first part of it is not asked for ever."""
    source, _, _, _ = expected("mp3_plain")
    origin = Origin(source)

    def same(request: httpx.Request, number: int) -> httpx.Response | None:
        headers = {"content-range": f"bytes 10000-10063/{len(source)}", "etag": '"origin-1"'}
        return httpx.Response(206, headers=headers, stream=Chunks(source[10000:10064]))

    origin.answer = same
    reads = Reads(origin.ask, tag='"origin-1"', total=len(source))
    await reads.cover(10000, 10128)
    got = bytearray()
    with anyio.fail_after(5), pytest.raises(httpx.RemoteProtocolError):
        async for chunk in reads.stream(10000, 10128):
            got += chunk
    assert bytes(got) == source[10000:10064] and len(origin.asked) == 2
    await reads.aclose()


async def test_a_spare_answer_taken_by_a_request_given_up_is_closed() -> None:
    """The spare answer is taken for a range further on than it is, and a request for the
    place itself is made beside the reading; the request is given up then (its client
    left, its time ran out): both answers are closed and their openings at the add-on
    given back - the spare one too, which nothing else holds by then."""
    asked = anyio.Event()
    responses: dict[int, httpx.Response] = {}
    returned: set[int] = set()

    async def ask(
        span: str | None, tag: str | None, **_: Any
    ) -> tuple[httpx.Response, Callable[[], None] | None]:
        assert span is not None
        start = int(span.removeprefix("bytes=").split("-", 1)[0])
        headers = {
            "etag": '"one"',
            "content-range": f"bytes {start}-299999/300000",
            "content-length": str(300000 - start),
        }
        responses[start] = httpx.Response(206, headers=headers, stream=Stalled())
        if start == 200000:
            asked.set()
        return responses[start], lambda: returned.add(start)

    reads = Reads(ask, tag='"one"', total=300000)
    await reads.speculate("bytes=100000-", 100000)
    async with anyio.create_task_group() as group:
        group.start_soon(reads.cover, 200000, 210000)
        with anyio.fail_after(5):
            await asked.wait()
        group.cancel_scope.cancel()
    await reads.aclose()
    assert sorted(responses) == [100000, 200000]
    assert all(response.is_closed for response in responses.values())
    assert returned == {100000, 200000}


class Stalling(httpx.AsyncByteStream):
    """A body of untold size that sends its first bytes and then nothing."""

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b"x" * 1000
        await anyio.sleep_forever()
        yield b""


async def test_an_answer_whose_read_was_given_up_has_no_clean_end() -> None:
    """An answer of a size not told whose read was given up midway says nothing of its end:
    what is read of it later ends with an error, never as a whole file."""

    async def ask(span: Any, tag: Any, **_: Any) -> Any:
        raise AssertionError("nothing more is asked for")

    reads = Reads(ask)
    await reads.adopt(httpx.Response(200, stream=Stalling()))
    got = b""
    with anyio.move_on_after(0.1):
        async for chunk in reads.stream(0, None):
            got += chunk
    assert got == b"x" * 1000
    with pytest.raises(httpx.RemoteProtocolError):
        async for chunk in reads.stream(len(got), None):
            got += chunk

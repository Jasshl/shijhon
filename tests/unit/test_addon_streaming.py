"""Add-on delivery: an add-on whose manifest declares no
``stream`` is asked for no audio; an HTTP 503 with a valid ``Retry-After`` at
``/stream/{id}`` is "not ready yet" - asked again within the add-on's budget, and no error;
and what Shijhon sends is counted per add-on (its address and manifest ``id``), not per
address."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest

from shijhon.config import DeliverySettings
from shijhon.delivery.addon import Addon, AddonError
from shijhon.delivery.bulk import BulkAcquisition, effective_capacity
from shijhon.delivery.pacing import Limits, Paces
from shijhon.delivery.playback import Deliverer
from shijhon.delivery.plays import PlaybackSettings, Track
from shijhon.delivery.signals import NoSource
from shijhon.delivery.sources import Source, SourceRegistry
from shijhon.delivery.traces import Departure, file_plays
from shijhon.store import Store
from tests.harness.library import tone

AUDIO = tone(440, 3, "flac").read_bytes()


class Body(httpx.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield AUDIO[:4096]
        yield AUDIO[4096:]


@dataclass
class Server:
    """An add-on behind a mock transport. ``preparing``: the first link requests answer
    503 with ``retry_after`` (None: no such header); ``stream_status``: every link request
    answers this status."""

    id: str = "demo.one"
    resources: tuple[str, ...] = ("isrc", "stream")
    preparing: int = 0
    retry_after: str | None = "0.2"
    stream_status: int | None = None
    calls: list[httpx.Request] = field(default_factory=list)

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        path = request.url.path.rsplit("/", 2)
        name = path[-1] if path[-2] != "stream" else "stream"
        if name == "manifest.json":
            body = {"id": self.id, "name": self.id, "resources": list(self.resources)}
            return httpx.Response(200, json=body)
        if name == "resolve-isrc":
            return httpx.Response(200, json={"trackId": request.url.params["isrc"]})
        if name == "availability":
            return httpx.Response(200, json={"available": True})
        if name == "stream":
            if self.preparing:
                self.preparing -= 1
                headers = {} if self.retry_after is None else {"retry-after": self.retry_after}
                return httpx.Response(503, json={"error": "preparing"}, headers=headers)
            if self.stream_status is not None:
                return httpx.Response(self.stream_status, json={"error": "unavailable"})
            audio = request.url.copy_with(path=request.url.path.rsplit("/stream/", 1)[0] + "/a")
            return httpx.Response(200, json={"url": str(audio.copy_with(query=None))})
        if name == "a":
            headers = {"content-length": str(len(AUDIO)), "content-type": "audio/flac"}
            return httpx.Response(200, headers=headers, stream=Body())
        return httpx.Response(404)

    def asked(self, endpoint: str) -> int:
        return sum(1 for c in self.calls if f"/{endpoint}" in c.url.path)


@asynccontextmanager
async def world(
    tmp_path: Path,
    servers: list[Server],
    bases: list[str] | None = None,
    *,
    together: bool = False,
    **settings: Any,
) -> AsyncIterator[tuple[Deliverer, list[Source]]]:
    """``together``: the add-ons are one step of the plan (else each a step of its own)."""
    store = await Store.open(tmp_path / "state.sqlite3")
    registry = SourceRegistry(store, limits=Limits(0, 4, 0))
    bases = bases or [f"https://demo{i}.example.invalid" for i in range(len(servers))]
    for index, base in enumerate(bases):
        await registry.add(str(index), base, step=1 if together else None)
    sources = await registry.enabled()
    for source, server in zip(sources, servers, strict=True):
        await source.http.aclose()
        source.http = source.addon.http = httpx.AsyncClient(
            transport=httpx.MockTransport(server.handle)
        )
    options: dict[str, Any] = {"budget_seconds": 2, "cooldown_seconds": 30, **settings}
    deliverer = Deliverer(registry, PlaybackSettings(**options))
    try:
        yield deliverer, sources
    finally:
        await registry.aclose()
        await store.close()


def track(number: int) -> Track:
    return Track(str(number), f"DMXXX2600{number:03}", f"Song {number}", "Demo", 3000)


async def play(deliverer: Deliverer, number: int) -> None:
    with anyio.fail_after(10):
        answer = await deliverer.open(track(number), None)
    await answer.close()


# --- add-ons that do not stream ---------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("plan", ["steps", "together", "checks"])
async def test_an_add_on_that_does_not_stream_is_asked_for_no_audio(
    tmp_path: Path, plan: str
) -> None:
    catalog = Server("demo.catalog", ("isrc", "search", "catalog", "availability"))
    audio = Server("demo.audio", ("isrc", "stream", "availability"))
    async with world(
        tmp_path, [catalog, audio], together=plan == "together", ready_checks=plan == "checks"
    ) as (d, sources):
        await play(d, 1)  # its manifest not known yet: read, and nothing more asked
        assert catalog.asked("resolve-isrc") == catalog.asked("stream") == 0
        assert catalog.asked("manifest.json") == 1 and audio.asked("stream") == 1
        assert not sources[0].streams and sources[1].streams
        assert [s.name for s in await d.registry.streaming()] == ["1"]
        for number in (2, 3):
            await play(d, number)
        # Never looked up, nor checked, nor asked for a link.
        assert catalog.asked("resolve-isrc") == catalog.asked("availability") == 0
        assert catalog.asked("stream") == 0 and audio.asked("stream") == 3
        assert sources[0].stats.failures == 0
        # A fetch ahead and warm-ahead too.
        with anyio.fail_after(10):
            await (await d.open(track(4), None, purpose="ahead")).close()
            await (await d.open(track(5), None, purpose="warm")).close()
        assert catalog.asked("resolve-isrc") == catalog.asked("stream") == 0
        # ... nor through the client's own lookup, whoever asks.
        assert await sources[0].addon.find(track(6).wanted) is None
        assert catalog.asked("resolve-isrc") == 0


@pytest.mark.anyio
async def test_downloads_and_preparations_leave_an_add_on_that_does_not_stream_out(
    tmp_path: Path,
) -> None:
    catalog = Server("demo.catalog", ("isrc", "search", "catalog"))
    audio = Server("demo.audio")
    async with world(tmp_path, [catalog, audio]) as (d, _):
        bulk = BulkAcquisition(d)
        try:
            with anyio.fail_after(10):
                answer = await bulk.open(track(1), "ann", background=True)
            await answer.close()
            with anyio.fail_after(10):
                await (await bulk.open(track(2), "ann")).close()
        finally:
            await bulk.aclose()
        assert catalog.asked("resolve-isrc") == catalog.asked("stream") == 0
        assert audio.asked("stream") == 2


@pytest.mark.anyio
async def test_an_add_on_whose_manifest_cannot_be_read_is_tried_as_before(tmp_path: Path) -> None:
    async def broken(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    audio = Server("demo.audio")
    async with world(tmp_path, [Server(), audio]) as (d, sources):
        await sources[0].http.aclose()
        sources[0].http = sources[0].addon.http = httpx.AsyncClient(
            transport=httpx.MockTransport(broken)
        )
        await play(d, 1)
        assert sources[0].streams  # (not known: it may)
        assert sources[0].stats.failures == 1 and audio.asked("stream") == 1


# --- "not ready yet": 503 with Retry-After --------------------------------------------------


@pytest.mark.anyio
async def test_a_preparing_add_on_is_asked_again_within_its_budget_and_counts_no_error(
    tmp_path: Path,
) -> None:
    preparing = Server(preparing=2, retry_after="0.3")
    two = Server("demo.two")
    async with world(tmp_path, [preparing, two], budget_seconds=4, cooldown_errors=1) as (d, s):
        began = anyio.current_time()
        await play(d, 1)
        # Asked again twice, after what it named (half a second at least): within its share.
        assert anyio.current_time() - began >= 1.0
        assert preparing.asked("stream") == 3 and s[0].stats.successes == 1
        assert two.asked("stream") == 0
        assert s[0].stats.failures == s[0].stats.errors_since_success == 0
        assert not d.registry.cooling(s[0].id)


@pytest.mark.anyio
async def test_a_preparing_add_on_not_ready_in_time_is_no_error_and_is_asked_again(
    tmp_path: Path,
) -> None:
    # It names more than its budget leaves: not asked again in this play, nor waited for.
    preparing = Server(preparing=1, retry_after="5")
    two = Server("demo.two", stream_status=404)
    async with world(tmp_path, [preparing, two], cooldown_errors=1) as (d, sources):
        source = sources[0]
        with anyio.fail_after(1.5), pytest.raises(NoSource, match="not ready within its budget"):
            await d.open(track(1), None)
        assert preparing.asked("stream") == 1
        assert source.stats.errors_since_success == 0 and not d.registry.cooling(source.id)
        # Its time without audio is recorded among its attempts, as one without audio.
        assert [a.delivered for a in source.stats.recent] == [False]
        # A client's retry asks it again (no "failed for this song" skip): ready now.
        await play(d, 1)
        assert preparing.asked("stream") == 2 and source.stats.successes == 1


@pytest.mark.anyio
async def test_a_preparing_add_on_that_never_gets_ready_uses_the_wait_and_no_more(
    tmp_path: Path,
) -> None:
    """In a play an add-on keeps trying until the client's wait, not its step's time."""
    preparing = Server(preparing=1000, retry_after="0.2")
    async with world(tmp_path, [preparing], budget_seconds=0.5, max_wait_seconds=2.0) as (
        d,
        sources,
    ):
        source = sources[0]
        began = anyio.current_time()
        with anyio.fail_after(4), pytest.raises(NoSource, match="asked again 3 times"):
            await d.open(track(1), None)
        # Asked at 0, 0.5, 1 and 1.5 s; then half a second is all that is left: not again.
        took = anyio.current_time() - began
        assert 1.4 <= took < 2.0 and preparing.asked("stream") == 4
        assert source.stats.errors_since_success == 0 and not d.registry.cooling(source.id)
        assert source.stats.recent[-1].seconds >= 1.4  # (the time it had, without audio)


@pytest.mark.anyio
async def test_its_own_budget_and_the_clients_wait_cap_bound_the_asking_again(
    tmp_path: Path,
) -> None:
    preparing = Server(preparing=1000, retry_after="0.2")
    async with world(tmp_path, [preparing], budget_seconds=0.5, max_wait_seconds=1.2) as (d, s):
        await d.registry.update(s[0].id, budget_seconds=5.0)  # a slow worker's own budget ...
        source = next(iter(await d.registry.enabled()))
        await source.http.aclose()
        source.http = source.addon.http = httpx.AsyncClient(
            transport=httpx.MockTransport(preparing.handle)
        )
        began = anyio.current_time()
        with anyio.fail_after(4), pytest.raises(NoSource):
            await d.open(track(1), None)
        assert anyio.current_time() - began < 1.6  # ... capped by the client's wait


@pytest.mark.anyio
@pytest.mark.parametrize("plan", ["steps", "together", "checks"])
async def test_a_continued_routing_asks_a_preparing_first_add_on_again(
    tmp_path: Path, plan: str
) -> None:
    """The first add-on said it was preparing - and moved on at once, not cut short by the
    wait cap - and the other lacked the song: a routing that continues it asks the first
    again (whether they were one step of the plan or two, with ready checks or without)."""
    preparing = Server(preparing=1, retry_after="5")
    lacking = Server("demo.two", stream_status=404)
    async with world(
        tmp_path,
        [preparing, lacking],
        together=plan == "together",
        ready_checks=plan == "checks",
    ) as (d, _):
        with anyio.fail_after(2), pytest.raises(NoSource, match="not ready"):
            await d.open(track(1), None)
        assert preparing.asked("stream") == 1
        lacked = lacking.asked("stream")
        with anyio.fail_after(5):
            answer = await d.open(track(1), None, resume=True)
        await answer.close()
        assert preparing.asked("stream") == 2 and lacking.asked("stream") == lacked


@pytest.mark.anyio
async def test_a_continued_routing_asks_a_preparing_add_on_again(tmp_path: Path) -> None:
    """An add-on not ready in time is not one the routing is done with - a
    routing that continues it (a download-first fetch's, say) asks it again."""
    preparing = Server(preparing=1, retry_after="5")
    async with world(tmp_path, [preparing]) as (d, _):
        with anyio.fail_after(2), pytest.raises(NoSource, match="not ready"):
            await d.open(track(1), None)
        with anyio.fail_after(5):
            answer = await d.open(track(1), None, resume=True)
        await answer.close()
        assert preparing.asked("stream") == 2


@pytest.mark.anyio
async def test_an_add_on_that_moves_on_at_once_is_not_timed_out_and_one_that_waits_is(
    tmp_path: Path,
) -> None:
    """An add-on that is not ready in time counts as a timeout only when the attempt
    waited until its time ran out. A Retry-After longer than what is left (the client's
    wait) moves on at once: nothing toward its timeouts or cooldown - and the time it took
    is still recorded. One asked again, still trying when the next step's add-on sends the
    song past its step's time, counts as slow."""
    primary = Server(preparing=1000, retry_after="40")
    async with world(tmp_path, [primary, Server("demo.two")], cooldown_timeouts=1) as (
        d,
        sources,
    ):
        source = sources[0]
        for number in (1, 2):
            began = anyio.current_time()
            await play(d, number)  # from the other at once
            assert anyio.current_time() - began < 1.0
        assert source.stats.timeouts_since_delivery == 0 and not d.registry.cooling(source.id)
        assert source.stats.failures == 0 and len(source.stats.recent) == 2
        primary.retry_after = "0.2"  # asked again until its time runs out: its timeout
        await play(d, 3)
        assert source.stats.timeouts_since_delivery == 1 and d.registry.cooling(source.id)


@pytest.mark.anyio
async def test_a_bulk_attempt_keeps_its_deadline_after_waiting_for_the_songs_routing(
    tmp_path: Path,
) -> None:
    """A download's link request after a wait for the song's routing gets what
    is left of its time, not a whole budget again."""
    preparing = Server(preparing=1000, retry_after="0.2")
    async with world(tmp_path, [preparing], budget_seconds=1.2) as (d, _):
        bulk = BulkAcquisition(d)
        try:
            await d.registry.streaming()
            held = anyio.Event()

            async def hold() -> None:
                async with d._routing_lock("1"):
                    held.set()
                    await anyio.sleep(0.8)

            async with anyio.create_task_group() as group:
                group.start_soon(hold)
                await held.wait()
                began = anyio.current_time()
                with anyio.fail_after(4), pytest.raises(NoSource):
                    await bulk.open(track(1), "ann")
                assert anyio.current_time() - began < 1.5  # 1.2 s in all, not 0.8 + 1.2
        finally:
            await bulk.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("retry_after", [None, "soon"])
async def test_a_503_without_a_valid_retry_after_stays_an_error(
    tmp_path: Path, retry_after: str | None
) -> None:
    failing = Server(preparing=1000, retry_after=retry_after)
    async with world(tmp_path, [failing, Server("demo.two")], cooldown_errors=1) as (d, s):
        await play(d, 1)  # from the second
        assert failing.asked("stream") == 1  # not asked again
        assert s[0].stats.errors_since_success == 1 and d.registry.cooling(s[0].id)


@pytest.mark.anyio
async def test_the_client_tells_a_503_with_retry_after_from_one_without() -> None:
    answers = [
        httpx.Response(503, headers={"retry-after": "3"}, json={"error": "anything"}),
        httpx.Response(503, json={"error": "preparing"}),
        httpx.Response(502, headers={"retry-after": "3"}),
    ]

    async def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/manifest.json"):
            return httpx.Response(200, json={"id": "demo", "resources": ["stream"]})
        return answers.pop(0)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    addon = Addon("https://addon.example.invalid", None, http)
    with pytest.raises(AddonError) as preparing:
        await addon.stream("t1")
    assert preparing.value.kind == "preparing" and preparing.value.retry_after == 3.0
    for _ in range(2):
        with pytest.raises(AddonError) as failed:
            await addon.stream("t1")
        assert failed.value.kind == "failed"
    await http.aclose()


# --- limits per add-on ------------------------------------------------------------------------


@pytest.mark.anyio
async def test_add_ons_at_one_address_count_apart_and_one_added_twice_shares(
    tmp_path: Path,
) -> None:
    bridge = "http://127.0.0.1:4759"
    one, two, again = Server("demo.one"), Server("demo.two"), Server("demo.one")
    bases = [f"{bridge}/one", f"{bridge}/two", f"{bridge}/one?quality=high"]
    async with world(tmp_path, [one, two, again], bases) as (d, sources):
        for source in sources:
            assert source.pace is d.registry.paces.of(bridge)  # its address's, unread
            await source.addon.manifest()
        first, second, twice = (s.pace for s in sources)
        assert first is not None and second is not None
        assert first is twice and first is not second
        assert first is not d.registry.paces.of(bridge)
        # The manifest reads took their turns at the address, and count at each add-on too.
        assert (first.sent, second.sent) == (2, 1)
        # Listed again (a changed configuration): known by its manifest's id from the start.
        d.registry.limit(Limits(0, 4, 0))
        await d.registry.invalidate()
        assert [s.pace for s in await d.registry.enabled()] == [first, second, first]
        # A 429 from one add-on leaves the others at its address alone.
        first.limited(30.0)
        assert d.registry.cooling(sources[0].id) and d.registry.cooling(sources[2].id)
        assert not d.registry.cooling(sources[1].id)
        # Downloads count apart too, and one added twice shares its cap.
        stored = await d.registry.stored()
        assert [s.identity for s in stored] == ["demo.one", "demo.two", "demo.one"]
        assert effective_capacity(stored, 2, 1) == effective_capacity(sources, 2, 1)
        await d.registry.update(sources[0].id, downloads=1)
        stored = await d.registry.stored()
        caps = effective_capacity(stored, 2, 1)
        assert caps[sources[0].id] == caps[sources[2].id] == (1, 1)
        assert caps[sources[1].id] == (2, 1)


@pytest.mark.anyio
async def test_the_dashboards_manifest_requests_count_at_the_add_on_they_are_for(
    tmp_path: Path,
) -> None:
    """A manifest check of a configured add-on (its manifest's address, or a hop
    of its redirect at the same origin) counts at that add-on - its pause holds it, and its
    429 pauses that add-on; another origin's hop counts at that address."""
    bridge = "http://127.0.0.1:4759"
    bases = [f"{bridge}/one", f"{bridge}/two"]
    async with world(tmp_path, [Server("demo.one"), Server("demo.two")], bases) as (d, s):
        for source in s:
            await source.addon.manifest()
        one = await d.registry.pace_at(f"{bridge}/one/manifest.json", bases[0])
        assert one is s[0].pace and one is not s[1].pace
        assert await d.registry.pace_at(f"{bridge}/moved/manifest.json", bases[0]) is one
        elsewhere = await d.registry.pace_at("https://cdn.example.invalid/m.json", bases[0])
        assert elsewhere is d.registry.paces.of("https://cdn.example.invalid")
        # A new address (nothing configured there): the address's own count.
        assert await d.registry.pace_at(f"{bridge}/new/manifest.json", f"{bridge}/new") is (
            d.registry.paces.of(bridge)
        )
        assert one is not None
        one.limited(30.0)
        assert d.registry.cooling(s[0].id) and not d.registry.cooling(s[1].id)


def test_the_new_defaults_are_5_a_second_after_10_at_once() -> None:
    delivery = DeliverySettings()
    assert (delivery.addon_requests_per_second, delivery.addon_request_burst) == (5.0, 10)
    assert delivery.addon_audio_openings == 4
    pace = Paces().of("https://addon.example.invalid")
    assert pace is not None and pace.limits == Limits(5.0, 10, 4)


@pytest.mark.anyio
@pytest.mark.parametrize("shared", [False, True])
async def test_a_lookup_timeout_is_a_timeout_unless_it_was_another_request_s(
    tmp_path: Path, shared: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lookup that took too long is the add-on's timeout, as audio's is; one this request
    shared - another request's lookup, waited for - is not counted again here."""
    from shijhon.delivery import signals

    async with world(tmp_path, [Server()]) as (d, sources):
        source = sources[0]

        async def slow_lookup(*args: Any, **kwargs: Any) -> None:
            raise AddonError("timeout", "ReadTimeout", shared=shared)

        monkeypatch.setattr(source.addon, "find", slow_lookup)
        with pytest.raises(signals._Failed) as caught:
            await d._resolve_at(source, track(1), 2.0)
        assert isinstance(caught.value, signals._TimedOut) is not shared


def test_a_sign_in_answer_pauses_a_background_song_s_add_on() -> None:
    """A playlist preparation waits for an add-on whose operator must sign in, as for one
    rate limited - it is not ruled out for the song."""
    from shijhon.delivery import bulk, signals

    assert bulk._limited(AddonError("sign_in", "needs sign-in"))
    assert bulk._limited(signals._SignIn("needs sign-in"))
    assert not bulk._limited(AddonError("failed", "add-on error (HTTP 503)"))


# --- the plan's order: an add-on outside the plan ---------------------------------------------


class SlowStream(Server):
    """An add-on whose link requests take longer than any step."""

    async def handle(self, request: httpx.Request) -> httpx.Response:
        if "/stream/" in request.url.path:
            await anyio.sleep(8)
        return await super().handle(request)


class HangingManifest(Server):
    """An add-on whose manifest does not come (an unreachable catalog-only add-on)."""

    async def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("manifest.json"):
            self.calls.append(request)
            await anyio.sleep(8)
        return await super().handle(request)


def _rewired(sources: list[Source], servers: list[Server]) -> None:
    """The rebuilt add-ons (a saved plan rebuilds them, their manifests unknown again)
    behind their mock transports."""
    for source in sources:
        server = servers[int(source.name)]
        source.http = source.addon.http = httpx.AsyncClient(
            transport=httpx.MockTransport(server.handle)
        )


async def _timed(deliverer: Deliverer, number: int) -> float:
    began = anyio.current_time()
    await play(deliverer, number)
    return anyio.current_time() - began


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("layout", "manifest"),
    [("between", "readable"), ("between", "hanging"), ("first", "hanging")],
)
async def test_an_add_on_outside_the_plan_is_asked_after_the_plan_s_steps(
    tmp_path: Path, layout: str, manifest: str
) -> None:
    """A catalog-only add-on keeps its place in the list but has a step of its own after
    the plan's: while its manifest is not known (after every rebuild, or while it cannot
    be read) it never parts a step's add-ons, nor goes before them."""
    catalog = (Server if manifest == "readable" else HangingManifest)(
        "demo.catalog", ("isrc", "search", "catalog")
    )
    slow, fast = SlowStream("demo.slow"), Server("demo.fast")
    servers: list[Server] = [slow, catalog, fast] if layout == "between" else [catalog, slow, fast]
    async with world(tmp_path, servers) as (d, sources):
        by_server = {id(server): source.id for server, source in zip(servers, sources, strict=True)}
        plan = [by_server[id(slow)], by_server[id(fast)]]
        await d.registry.arrange([(plan, 2.0)])  # one step of 2 s: the slow and the fast
        rebuilt = await d.registry.enabled()
        _rewired(rebuilt, servers)
        listed = [s.id for s in rebuilt]
        assert listed.index(by_server[id(catalog)]) == (1 if layout == "between" else 0)
        streaming = [s.id for s in await d.registry.streaming()]
        assert streaming == [*plan, by_server[id(catalog)]]  # (its manifest not read yet)
        # The fast add-on starts with the slow one: no step's time is waited.
        assert await _timed(d, 1) < 1.0
        assert fast.asked("stream") == 1
        if manifest == "hanging":
            assert await _timed(d, 2) < 1.0  # (still unknown: never in the way)


@pytest.mark.anyio
async def test_an_add_on_outside_the_plan_does_not_delay_the_plan_s_next_step(
    tmp_path: Path,
) -> None:
    catalog = HangingManifest("demo.catalog", ("isrc", "search", "catalog"))
    slow, fast = SlowStream("demo.slow"), Server("demo.fast")
    servers: list[Server] = [slow, catalog, fast]
    async with world(tmp_path, servers) as (d, sources):
        await d.registry.arrange([([sources[0].id], 1.0), ([sources[2].id], 1.0)])
        _rewired(await d.registry.enabled(), servers)
        took = await _timed(d, 1)  # the fast one joins after the slow one's step alone
        assert 0.9 <= took < 1.8 and catalog.asked("manifest.json") == 0


# --- sign-in answers ----------------------------------------------------------------------------

SIGNED_OUT = {"error": "needs_sign_in", "url": "https://demo-manage.example.invalid/x"}


@dataclass
class SignedOut(Server):
    """``at``: the endpoint that answers that its operator must sign in again ("stream",
    "availability", "mpd": its audio's DASH manifest, "audio": once ``lapsed``, its audio
    and its links)."""

    at: str = "stream"
    lapsed: bool = True

    async def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if self.at == "mpd" and "/stream/" in path:
            self.calls.append(request)
            base = str(request.url.copy_with(query=None)).split("/stream/")[0]
            return httpx.Response(200, json={"url": base + "/a.mpd", "manifest": "dash"})
        signed_out = {
            "stream": "/stream/" in path,
            "availability": path.endswith("/availability"),
            "mpd": path.endswith("/a.mpd"),
            "audio": self.lapsed and ("/stream/" in path or path.endswith("/a")),
        }[self.at]
        if signed_out:
            self.calls.append(request)
            return httpx.Response(503, json=SIGNED_OUT)
        return await super().handle(request)


@pytest.mark.anyio
@pytest.mark.parametrize("beside", [None, "cooling"])
async def test_an_add_on_that_needs_sign_in_is_not_asked_when_every_add_on_cools_down(
    tmp_path: Path, beside: str | None
) -> None:
    """Every add-on left cools down: they are asked all the same - not one passed over
    until its operator signs in."""
    signed_out = SignedOut("demo.signedout")
    servers: list[Server] = [signed_out]
    if beside is not None:
        servers.append(Server("demo.broken", stream_status=500))
    async with world(tmp_path, servers, cooldown_errors=1) as (d, sources):
        with pytest.raises(NoSource):
            await play(d, 1)
        assert d.registry.passed_over_for_sign_in(sources[0].id)
        if beside is not None:
            assert d.registry.cooling(sources[1].id)
        asked = signed_out.asked("stream")
        with pytest.raises(NoSource):
            await play(d, 2)
        assert signed_out.asked("stream") == asked
        steps = d.recent[-1].steps
        assert "0: needs sign-in" in steps
        # (Asked all the same: only one that cools down - none when it is alone.)
        assert ("every add-on cools down: asked all the same" in steps) is (beside is not None)
        if beside is not None:
            assert servers[1].asked("stream") == 2  # (the one cooling down: asked anyway)


@pytest.mark.anyio
async def test_a_readiness_check_that_says_sign_in_is_noted(tmp_path: Path) -> None:
    first = Server("demo.first")
    other = SignedOut("demo.other", ("isrc", "stream", "availability"), at="availability")
    async with world(tmp_path, [first, other], ready_checks=True, ready_handover_seconds=0.1) as (
        d,
        sources,
    ):
        await play(d, 1)
        assert other.asked("availability") == 1
        attention = d.registry.attention(sources[1].id)
        assert attention is not None and attention.url == SIGNED_OUT["url"]
        assert d.registry.passed_over_for_sign_in(sources[1].id)
        assert sources[1].stats.failures == 0
        await play(d, 2)
        assert other.asked("availability") == 1  # (passed over: not checked again)


class SlowFailure(Server):
    async def handle(self, request: httpx.Request) -> httpx.Response:
        if "/stream/" in request.url.path:
            await anyio.sleep(0.15)
        return await super().handle(request)


@pytest.mark.anyio
@pytest.mark.parametrize(("handover", "together"), [(0, False), (0.05, False), (0, True)])
async def test_a_later_step_whose_check_says_sign_in_is_not_started(
    tmp_path: Path, handover: float, together: bool
) -> None:
    """An add-on says it needs sign-in to its readiness check - a later step's while the
    first step runs, or any while the checks are waited for (``handover`` 0, also one of
    the first step): it is not started when its step comes."""
    first = SlowFailure("demo.first", stream_status=500)
    second = SignedOut("demo.second", ("isrc", "stream", "availability"), at="availability")
    async with world(
        tmp_path,
        [first, second],
        together=together,
        ready_checks=True,
        ready_handover_seconds=handover,
    ) as (d, sources):
        with pytest.raises(NoSource):
            await play(d, 1)
        assert second.asked("availability") == 1
        assert second.asked("resolve-isrc") == second.asked("stream") == 0
        assert "1: needs sign-in" in d.recent[-1].steps
        assert d.registry.passed_over_for_sign_in(sources[1].id)


@pytest.mark.anyio
async def test_a_dash_manifest_that_says_sign_in_is_no_error(tmp_path: Path) -> None:
    import shutil

    from shijhon.delivery.dash import Dash

    server = SignedOut("demo.dash", at="mpd")
    async with world(tmp_path, [server], dash_start="complete", cooldown_errors=1) as (d, s):
        d.dash = Dash(tmp_path / "dash", shutil.which("ffmpeg") or "ffmpeg")
        with pytest.raises(NoSource):
            await play(d, 1)
        source = s[0]
        assert server.asked("a.mpd") == 1
        attention = d.registry.attention(source.id)
        assert attention is not None and attention.url == SIGNED_OUT["url"]
        assert source.stats.failures == source.stats.errors_since_success == 0
        assert d.registry.passed_over_for_sign_in(source.id)
        assert list(source.stats.recent) == []  # (no failed start)


@pytest.mark.anyio
async def test_a_later_dash_segment_that_says_sign_in_is_noted(tmp_path: Path) -> None:
    """A DASH file served at once: its audio began, and a later segment, fetched in the
    background, says the operator must sign in again. The answer ends early, as for any
    segment that does not come, and the sign-in is noted with its page - no error."""
    import shutil

    from shijhon.delivery.dash import Dash
    from tests.harness.dash_fixtures import dash_audio
    from tests.unit import test_dash

    gate, answered = anyio.Event(), anyio.Event()
    segments = test_dash.Server(dash_audio("unit-later-sign-in", 6))
    addon = Server("demo.dash")

    async def handle(request: httpx.Request) -> httpx.Response:
        if "/stream/" in request.url.path:
            return httpx.Response(200, json={"url": test_dash.MANIFEST, "manifest": "dash"})
        host = request.url.host
        if host in ("manifests.example", "cdn.example"):
            name = request.url.path.rsplit("/", 1)[-1]
            if (
                host == "cdn.example"
                and name.endswith("00002.m4s")
                and not request.headers.get("range")
            ):
                await gate.wait()
                answered.set()
                return httpx.Response(503, json=SIGNED_OUT)
            return await segments.handle(request)
        return await addon.handle(request)

    async with world(tmp_path, [addon], length_tolerance_seconds=10) as (d, sources):
        source = sources[0]
        await source.http.aclose()
        source.http = source.addon.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        async with anyio.create_task_group() as group:
            d.dash = Dash(
                tmp_path / "dash", shutil.which("ffmpeg") or "ffmpeg", spawn=group.start_soon
            )
            opened = await d.open(track(1), None)
            try:
                assert source.stats.successes == 1 and d.registry.attention(source.id) is None
                gate.set()
                with pytest.raises(httpx.ReadError, match="needs sign-in"):
                    async for _ in opened.body:
                        pass
                assert answered.is_set()
                attention = d.registry.attention(source.id)
                assert attention is not None and attention.url == SIGNED_OUT["url"]
                assert d.registry.passed_over_for_sign_in(source.id)
                assert source.stats.errors_since_success == 0
            finally:
                await opened.close()
                group.cancel_scope.cancel()


@pytest.mark.anyio
async def test_a_sign_in_answer_at_a_song_s_older_link_is_no_failure(tmp_path: Path) -> None:
    server = SignedOut("demo.lapsing", at="audio", lapsed=False)
    async with world(tmp_path, [server]) as (d, sources):
        await play(d, 1)
        server.lapsed = True  # its operator must sign in again: the link it gave says so
        with pytest.raises(NoSource):
            await play(d, 1)
        source = sources[0]
        assert d.registry.attention(source.id) is not None
        assert source.stats.failures == 0 and source.stats.last_failure is None


@pytest.mark.anyio
async def test_a_download_first_fetch_notes_a_manifest_that_says_sign_in(
    tmp_path: Path,
) -> None:
    async def signed_out(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json=SIGNED_OUT)

    async with world(tmp_path, [Server(), Server("demo.two")]) as (d, sources):
        await sources[0].http.aclose()
        sources[0].http = sources[0].addon.http = httpx.AsyncClient(
            transport=httpx.MockTransport(signed_out)
        )
        left_out = await d.not_for_downloads()
        assert [s.id for s, _ in left_out] == [sources[0].id]
        attention = d.registry.attention(sources[0].id)
        assert attention is not None and attention.url == SIGNED_OUT["url"]
        assert sources[0].stats.failures == 0


# --- a continued routing ------------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_continued_routing_asks_every_add_on_the_wait_cap_cut_short_first(
    tmp_path: Path,
) -> None:
    servers: list[Server] = [SlowStream("demo.a"), SlowStream("demo.b"), Server("demo.c")]
    async with world(tmp_path, servers, budget_seconds=6, max_wait_seconds=1.0) as (d, sources):
        await d.registry.arrange([([sources[0].id, sources[1].id], 6.0), ([sources[2].id], 6.0)])
        _rewired(await d.registry.enabled(), servers)
        with anyio.fail_after(5), pytest.raises(NoSource):
            await d.open(track(1), None)
        left = d._resumable(track(1).song_id)
        assert left is not None
        assert sorted(left.cut) == [sources[0].id, sources[1].id]
        plan, _ = await d._left_plan(left)
        ids = [s.id for s in plan]
        assert sorted(ids[:2]) == [sources[0].id, sources[1].id] and ids[2:] == [sources[2].id]


# --- Diagnostics: a song whose own file plays -------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("servers", [[], [Server(stream_status=404)]])
async def test_no_audio_at_the_add_ons_for_a_song_whose_file_plays_is_noted_so(
    tmp_path: Path, servers: list[Server]
) -> None:
    """A song whose file in the library is below the listener's minimum is asked for at the
    add-ons first; with none set up, or none that has it, its file plays: Diagnostics notes
    that play as one of its file, with why, never as one without audio. Without a file to
    fall back to it stays a play without audio."""
    async with world(tmp_path, servers) as (d, _):
        with file_plays(), anyio.fail_after(10), pytest.raises(NoSource):
            await d.open(track(1), None)
        [noted] = d.recent
        assert noted.file and noted.served == "" and noted.ended
        assert noted.purpose == "play" and noted.title == "Song 1"
        with anyio.fail_after(10), pytest.raises(NoSource):
            await d.open(track(2), None)
        assert not d.recent[-1].file and d.recent[-1].ended
        # A client that left meanwhile got no file either: no audio, as before.
        departure = Departure()
        departure.at = d.clock()
        with file_plays(), anyio.fail_after(10), pytest.raises(NoSource):
            await d.open(track(3), None, departure=departure)
        assert not d.recent[-1].file and "the client left" in d.recent[-1].ended


# --- a plain link that answers with an HLS playlist -------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize(
    "content_type", ["application/vnd.apple.mpegurl", "application/octet-stream", "text/plain"]
)
async def test_a_plain_link_that_answers_with_an_hls_playlist_is_joined(
    tmp_path: Path, content_type: str
) -> None:
    """The link names no playlist (no ``manifest``, no ``.m3u8``): its answer's content
    type says it is one, or - a generic or text type - its first bytes do."""
    import shutil

    from shijhon.delivery.dash import Dash
    from tests.harness.hls_fixtures import hls_audio
    from tests.unit import test_hls_join

    playlists = test_hls_join.Server(hls_audio("unit-plain-hls", 6, "ts"))
    playlists.content_type = content_type
    addon = Server("demo.plain-hls")

    async def handle(request: httpx.Request) -> httpx.Response:
        if "/stream/" in request.url.path:
            return httpx.Response(200, json={"url": "https://lists.example/t/1/play"})
        if request.url.host in ("lists.example", "cdn.example"):
            return await playlists.handle(request)
        return await addon.handle(request)

    async with world(tmp_path, [addon]) as (d, sources):
        source = sources[0]
        await source.http.aclose()
        source.http = source.addon.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        d.dash = Dash(tmp_path / "dash", shutil.which("ffmpeg") or "ffmpeg")
        song = Track("1", "DMXXX2600001", "Song 1", "Demo", 6000)
        with anyio.fail_after(20):
            opened = await d.open(song, None)
        try:
            assert opened.body is not None
            data = b"".join([chunk async for chunk in opened.body])
        finally:
            await opened.close()
    assert data[4:8] == b"ftyp" and data.find(b"moov") < data.find(b"mdat")
    lists = [r for r in playlists.seen if r.url.host == "lists.example"]
    assert len(lists) == 2  # (once as the link's answer, once by the join)
    assert [r for r in playlists.seen if r.url.host == "cdn.example"]


@pytest.mark.anyio
async def test_audio_of_a_generic_type_is_read_on_as_it_came(tmp_path: Path) -> None:
    """A small file of a generic content type has its first bytes read (it might be a
    playlist): the answer goes on whole, from those bytes."""

    class Generic(Server):
        async def handle(self, request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/a"):
                self.calls.append(request)
                headers = {
                    "content-length": str(len(AUDIO)),
                    "content-type": "application/octet-stream",
                }
                return httpx.Response(200, headers=headers, stream=Body())
            return await super().handle(request)

    server = Generic("demo.generic")
    async with world(tmp_path, [server]) as (d, _):
        with anyio.fail_after(10):
            opened = await d.open(track(1), None)
        try:
            assert opened.body is not None
            data = b"".join([chunk async for chunk in opened.body])
        finally:
            await opened.close()
    assert data == AUDIO and server.asked("a") == 1


async def _plain_hls_world(tmp_path: Path) -> tuple[Any, Server]:
    """(handle, the playlists' server) for an add-on whose link names no playlist and
    whose origin answers ranges, with a generic content type."""
    from tests.harness.hls_fixtures import hls_audio
    from tests.unit import test_hls_join

    playlists = test_hls_join.Server(hls_audio("unit-plain-hls", 6, "ts"))
    playlists.content_type = "application/octet-stream"
    addon = Server("demo.plain-hls")

    async def handle(request: httpx.Request) -> httpx.Response:
        if "/stream/" in request.url.path:
            return httpx.Response(200, json={"url": "https://lists.example/t/1/play"})
        if request.url.host in ("lists.example", "cdn.example"):
            return await playlists.handle(request)
        return await addon.handle(request)

    return handle, playlists


@pytest.mark.anyio
@pytest.mark.parametrize("origin", ["plain", "capped", "byte order mark", "flaky"])
@pytest.mark.parametrize("first", ["head", "bytes=0-1", "bytes=200-", "bytes=60000-"])
async def test_a_cold_head_short_range_or_seek_of_a_generic_link_is_the_song_s(
    tmp_path: Path, first: str, origin: str
) -> None:
    """The first request for the song is a HEAD (one byte asked of the add-on), a short
    range, a seek within the playlist's size or past its end (the origin answers 416): the
    link's first bytes, read once, tell it is a playlist - the answer is the joined song's,
    as the whole file asked for afterwards shows. Also from an origin that answers a range
    with one byte at most ("capped"; "byte order mark": a playlist that starts with one, cut
    by the cap), and from one whose first answer for those bytes is an HTTP 503 ("flaky")."""
    import shutil

    from shijhon.delivery.dash import Dash

    handle, playlists = await _plain_hls_world(tmp_path)
    cap = None if origin in ("plain", "flaky") else 1
    playlists.cap = cap  # (an origin that answers a range with one byte at most)
    if origin == "byte order mark":
        playlists.bom = True
    if origin == "flaky":  # (the first request for the first bytes alone: a 503)
        failing = [True]
        served = handle

        async def handle(request: httpx.Request) -> httpx.Response:
            if request.headers.get("range") == "bytes=0-63" and failing:
                failing.clear()
                return httpx.Response(503)
            return await served(request)

    async with world(tmp_path, [Server("demo.plain-hls")]) as (d, sources):
        source = sources[0]
        await source.http.aclose()
        source.http = source.addon.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        d.dash = Dash(tmp_path / "dash", shutil.which("ffmpeg") or "ffmpeg")
        song = Track("1", "DMXXX2600001", "Song 1", "Demo", 6000)

        async def answer(
            range_header: str | None, head: bool = False
        ) -> tuple[int, dict[bytes, bytes], bytes]:
            with anyio.fail_after(20):
                opened = await d.open(song, range_header, head=head)
            try:
                data = b"" if opened.body is None else b"".join([c async for c in opened.body])
            finally:
                await opened.close()
            return opened.status, dict(opened.headers), data

        status, headers, data = await answer(None if first == "head" else first, first == "head")
        _, _, whole = await answer(None)
    assert whole[4:8] == b"ftyp" and len(whole) > 60_000
    if first == "head":
        assert status == 200 and data == b""
        assert headers[b"content-length"] == str(len(whole)).encode()
        assert headers[b"content-type"] == b"audio/mp4"
    else:
        start, _, end = first[6:].partition("-")
        assert status == 206 and data == whole[int(start) : int(end) + 1 if end else None]
    asked = [r for r in playlists.seen if r.url.host == "lists.example"]
    # The request, the first bytes (up to #EXTM3U's seven and a byte order mark's three, a
    # byte a time when capped), the join's - once for the link.
    assert len(asked) <= {"plain": 3, "flaky": 3, "capped": 10, "byte order mark": 13}[origin]


@pytest.mark.anyio
async def test_a_generic_answer_is_let_go_as_soon_as_its_first_bytes_rule_out_a_playlist() -> None:
    """A chunked FLAC of a generic type: its first chunk says FLAC, and the answer goes on
    at once - not after its next chunk."""
    from shijhon.delivery.plays import PLAYLIST, _sniffed

    class Slow(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"fLaC\x00\x00\x00\x22"
            await anyio.sleep(2)
            yield b"rest"

    response = httpx.Response(
        200,
        headers={"content-type": "application/octet-stream"},
        stream=Slow(),
        request=httpx.Request("GET", "https://cdn.example/a"),
    )
    began = anyio.current_time()
    sniffed = await _sniffed(response)
    assert anyio.current_time() - began < 0.5
    assert sniffed.extensions[PLAYLIST] is False
    first = await sniffed.aiter_bytes().__anext__()
    assert first.startswith(b"fLaC")


@pytest.mark.anyio
@pytest.mark.parametrize("manifest", ["hls", "dash"])
@pytest.mark.parametrize("tags", ["late", "none"])
async def test_a_join_begins_while_a_catalog_song_s_tags_are_computed(
    tmp_path: Path, manifest: str, tags: str
) -> None:
    """A catalog song played before its commit, its link an HLS playlist or a DASH manifest
    joined first: the join's segments are asked for at once, not after its tags. Tags that
    come later than the time they are waited for but before the join ends are in the file
    served; none: the file as it is."""
    import shutil
    import time

    from mutagen.flac import FLAC

    from shijhon.delivery.dash import Dash
    from shijhon.delivery.plays import Coming
    from tests.harness.dash_fixtures import dash_audio
    from tests.harness.hls_fixtures import hls_audio
    from tests.unit import test_dash, test_hls_join

    if manifest == "hls":
        media = test_hls_join.Server(hls_audio("unit-tags-beside", 6, "flac"))
        media.delays["seg_1.m4s"] = 1.0
        url, hosts = test_hls_join.PLAYLIST, ("lists.example", "cdn.example")
    else:
        media = test_dash.Server(dash_audio("unit-tags-beside", 6))
        media.segment_delay = 1.0
        url, hosts = test_dash.MANIFEST, ("manifests.example", "cdn.example")
    addon = Server("demo.tags")
    asked: list[float] = []  # (when each segment was asked for)

    async def handle(request: httpx.Request) -> httpx.Response:
        if "/stream/" in request.url.path:
            return httpx.Response(200, json={"url": url, "manifest": manifest})
        if request.url.host in hosts:
            if request.url.host == "cdn.example":
                asked.append(time.monotonic())
            return await media.handle(request)
        return await addon.handle(request)

    computed: list[float] = []

    async def work() -> str | None:
        await anyio.sleep(0.6)
        computed.append(time.monotonic())
        return '{"TITLE": ["Made-up title"]}' if tags == "late" else None

    async with world(tmp_path, [addon], dash_start="complete") as (d, sources):
        source = sources[0]
        await source.http.aclose()
        source.http = source.addon.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        d.dash = Dash(tmp_path / "dash", shutil.which("ffmpeg") or "ffmpeg")
        song = Track("1", "DMXXX2600001", "Song 1", "Demo", 6000, coming=Coming(work))
        with anyio.fail_after(20):
            opened = await d.open(song, None)
        try:
            assert opened.body is not None
            data = b"".join([chunk async for chunk in opened.body])
        finally:
            await opened.close()
    assert asked and computed and asked[0] < computed[0]  # (the join did not wait for them)
    path = tmp_path / "served.flac"
    path.write_bytes(data)
    if tags == "late":
        assert FLAC(path)["title"] == ["Made-up title"] and opened.final is not None
    else:
        assert "title" not in (FLAC(path).tags or {}) and opened.final is None


def _tagged_world_handle(
    manifest: str, media: Any, url: str, hosts: tuple[str, ...], addon: Server
) -> Any:
    async def handle(request: httpx.Request) -> httpx.Response:
        if "/stream/" in request.url.path:
            return httpx.Response(200, json={"url": url, "manifest": manifest})
        if request.url.host in hosts:
            return await media.handle(request)
        return await addon.handle(request)

    return handle


@pytest.mark.anyio
@pytest.mark.parametrize("manifest", ["hls", "dash"])
async def test_a_link_s_file_stays_plain_once_it_went_out_plain(
    tmp_path: Path, manifest: str
) -> None:
    """A catalog song played before its commit whose tags come only after its first whole
    answer went out without them: a range of the same play and link - and one asked for
    while the join ran - get the very file that answer was (its ETag, its bytes), not a
    tagged copy (a link has one form, fixed at its first request)."""
    import shutil

    from shijhon.delivery.dash import Dash
    from shijhon.delivery.plays import Coming
    from tests.harness.dash_fixtures import dash_audio
    from tests.harness.hls_fixtures import hls_audio
    from tests.unit import test_dash, test_hls_join

    if manifest == "hls":
        media: Any = test_hls_join.Server(hls_audio("unit-one-form", 6, "flac"))
        url, hosts = test_hls_join.PLAYLIST, ("lists.example", "cdn.example")
    else:
        media = test_dash.Server(dash_audio("unit-one-form", 6))
        url, hosts = test_dash.MANIFEST, ("manifests.example", "cdn.example")
    addon = Server("demo.one-form")
    release = anyio.Event()

    async def work() -> str | None:
        await release.wait()
        return '{"TITLE": ["Made-up title"]}'

    async def answer(d: Deliverer, song: Track, range_header: str | None) -> tuple[Any, bytes]:
        with anyio.fail_after(20):
            opened = await d.open(song, range_header)
        try:
            data = b"" if opened.body is None else b"".join([c async for c in opened.body])
        finally:
            await opened.close()
        return opened, data

    async with world(tmp_path, [addon], dash_start="complete") as (d, sources):
        source = sources[0]
        await source.http.aclose()
        handle = _tagged_world_handle(manifest, media, url, hosts, addon)
        source.http = source.addon.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        d.dash = Dash(tmp_path / "dash", shutil.which("ffmpeg") or "ffmpeg")
        song = Track("1", "DMXXX2600001", "Song 1", "Demo", 6000, coming=Coming(work))
        results: dict[str, tuple[Any, bytes]] = {}

        async def one(name: str, range_header: str | None) -> None:
            results[name] = await answer(d, song, range_header)

        async with anyio.create_task_group() as group:
            group.start_soon(one, "whole", None)
            await anyio.sleep(0.05)
            group.start_soon(one, "meanwhile", "bytes=5000-5050")
        release.set()  # (the tags, now)
        await anyio.sleep(0.1)
        later, part = await answer(d, song, "bytes=12000-12050")
    first, whole = results["whole"]
    _, meanwhile = results["meanwhile"]
    assert first.final is None  # (its tags were not there by the end of its join)
    tag = dict(first.headers)[b"etag"]
    assert dict(later.headers)[b"etag"] == tag and later.final is None
    assert part == whole[12000:12051] and meanwhile == whole[5000:5051]


@pytest.mark.anyio
@pytest.mark.parametrize("pending", [True, False])
@pytest.mark.parametrize("first", ["bytes=100-", None])
async def test_a_refused_playlist_ends_as_any_failure_while_tags_are_pending(
    tmp_path: Path, first: str | None, pending: bool
) -> None:
    """A playlist in several parts, the song's tags still being computed (or not): the
    refusal is the attempt's like any other, never an exception group. A first whole
    answer (the race) comes from the next add-on; a first seek, which has no file of a play
    to go on with, ends as a failed seek does (``PinBroken``) - with tags pending or not."""
    import shutil

    from shijhon.delivery.dash import Dash
    from shijhon.delivery.plays import Coming
    from shijhon.delivery.signals import PinBroken
    from tests.harness.hls_fixtures import hls_audio
    from tests.unit import test_hls_join

    media = test_hls_join.Server(hls_audio("unit-parts-pending", 6, "ts-parts"))
    hls_addon, direct = Server("demo.parts"), Server("demo.direct")

    async def work() -> str | None:
        await anyio.sleep(5)
        return None

    async with world(tmp_path, [hls_addon, direct]) as (d, sources):
        source = sources[0]
        await source.http.aclose()
        handle = _tagged_world_handle(
            "hls", media, test_hls_join.PLAYLIST, ("lists.example", "cdn.example"), hls_addon
        )
        source.http = source.addon.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        d.dash = Dash(tmp_path / "dash", shutil.which("ffmpeg") or "ffmpeg")
        coming = Coming(work) if pending else None
        song = Track("1", "DMXXX2600001", "Song 1", "Demo", 3000, coming=coming)
        if first is not None:
            with anyio.fail_after(20), pytest.raises(PinBroken, match="several parts"):
                await d.open(song, first)
            return
        with anyio.fail_after(20):
            opened = await d.open(song, None)
        try:
            data = b"" if opened.body is None else b"".join([c async for c in opened.body])
        finally:
            await opened.close()
        failure = sources[0].stats.last_failure or ""
    assert direct.asked("a") == 1 and data and opened.status == 200
    assert "ExceptionGroup" not in failure and "several parts" in failure

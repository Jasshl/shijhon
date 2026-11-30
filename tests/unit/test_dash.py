"""Joins of DASH links (``delivery.dash``) behind a mock transport: one join for requests
at once, a join that outlives the request that started it - up to the wait cap, as urgent
as the requests waiting for it -, only so many joins at once, the most urgent first, the
link's headers for its own origin only, ffmpeg killed when a join is canceled; and the
kept files - the least recently used go past the size, never the newest or one being read,
and what a stop left behind goes at start."""

from __future__ import annotations

import json
import shutil
import struct
import subprocess
import time
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest

from shijhon.delivery import dash as dash_module
from shijhon.delivery import finalform, pacing
from shijhon.delivery.dash import Dash, DashError, Joined, Link, Stream, _Job, _process
from shijhon.delivery.native import PREFIX
from tests.harness.dash_fixtures import dash_audio
from tests.harness.library import frequency_for, tone


def pcm_of(data: bytes) -> bytes:
    return subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", "pipe:0", "-f", "s16le", "-ac", "2",
         "-ar", "44100", "pipe:1"],
        input=data, capture_output=True, check=True,
    ).stdout  # fmt: skip


FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
MANIFEST = "https://manifests.example/t/1/out.mpd?sig=made-up"
CDN = "https://cdn.example/seg/"
SIGN_IN_PAGE = "https://manage.example/x"


class Server:
    """The manifest on one origin (its segments' addresses on another), the segments there.
    ``manifest``: the manifest's answer instead (a status, or an exception raised);
    ``moved``: the manifest's address redirects to another origin first."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.seen: list[httpx.Request] = []
        self.times: list[float] = []  # when each request came
        self.delay = 0.0
        self.manifest: int | Exception | None = None
        self.moved = False
        self.ranges = True  # the segments answer a range (a probe's one byte)
        self.span: str | None = None  # a range's Content-Range instead ("bytes 0-0/*")
        self.segment_delay = 0.0  # each media segment's (not a probe's)
        # "manifest", or "segment" (a media segment's): that answers that the add-on's
        # operator must sign in again
        self.signed_out: str | None = None

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        self.times.append(time.monotonic())
        if self.delay:
            await anyio.sleep(self.delay)
        if request.url.host == "manifests.example" and self.moved:
            return httpx.Response(302, headers={"location": "https://mirror.example/out.mpd"})
        manifest = request.url.host in ("manifests.example", "mirror.example")
        media = not manifest and "init" not in request.url.path
        if (self.signed_out == "manifest" and manifest) or (self.signed_out == "segment" and media):
            return httpx.Response(503, json={"error": "needs_sign_in", "url": SIGN_IN_PAGE})
        if manifest:
            if isinstance(self.manifest, Exception):
                raise self.manifest
            if self.manifest is not None:
                return httpx.Response(self.manifest)
            text = (self.folder / "out.mpd").read_text()
            for attribute in ('initialization="', 'media="'):
                text = text.replace(attribute, attribute + CDN)
            return httpx.Response(200, text=text, headers={"content-type": "application/dash+xml"})
        name = request.url.path.rsplit("/", 1)[1]
        data = (self.folder / name).read_bytes()
        wanted = request.headers.get("range", "")
        if self.segment_delay and not wanted and not name.startswith("init"):
            await anyio.sleep(self.segment_delay)
        if wanted.startswith("bytes=") and self.ranges:
            first, _, last = wanted[6:].partition("-")
            start, end = int(first), min(int(last), len(data) - 1)
            span = self.span or f"bytes {start}-{end}/{len(data)}"
            return httpx.Response(
                206, content=data[start : end + 1], headers={"content-range": span}
            )
        return httpx.Response(200, content=data)


def link(server: Server, **headers: str) -> Link:
    http = httpx.AsyncClient(transport=httpx.MockTransport(server.handle))
    return Link("k" * 64, MANIFEST, headers, http, None, "Made-up")


async def joined(
    joiner: Dash, the_link: Link, deadline: float = 30.0, lasting: float = 0.0
) -> Joined:
    return await joiner.joined(
        the_link,
        quality=("any", "lossless"),
        at_once=4,
        seconds=6.0,
        tolerance=1.0,
        deadline=time.monotonic() + deadline,
        lasting=lasting,
        limited=lambda named: None,
    )


@pytest.mark.anyio
async def test_requests_at_once_share_one_join_and_the_headers_stay_at_the_link_s_origin(
    tmp_path: Path,
) -> None:
    server = Server(dash_audio("unit-join", 6))
    joiner = Dash(tmp_path, FFMPEG)
    the_link = link(server, authorization="Bearer made-up")
    results: list[Joined] = []

    async def one() -> None:
        results.append(await joined(joiner, the_link))

    async with anyio.create_task_group() as group:
        for _ in range(3):
            group.start_soon(one)
    assert len({id(r) for r in results}) == 1 and results[0].content_type == "audio/flac"
    manifests = [r for r in server.seen if r.url.host == "manifests.example"]
    segments = [r for r in server.seen if r.url.host == "cdn.example"]
    assert len(manifests) == 1 and len(segments) == 4  # the FLAC's init and three segments
    assert manifests[0].headers["authorization"] == "Bearer made-up"
    assert all("authorization" not in r.headers for r in segments)
    assert all(r.headers["accept-encoding"] == "identity" for r in server.seen)
    # Kept: asked for again, nothing is fetched.
    server.seen.clear()
    assert await joined(joiner, the_link) is results[0] and server.seen == []


@pytest.mark.anyio
async def test_the_link_s_headers_are_not_sent_on_to_another_origin(tmp_path: Path) -> None:
    server = Server(dash_audio("unit-moved", 6))
    server.moved = True
    joiner = Dash(tmp_path, FFMPEG)
    await joined(
        joiner,
        link(
            server,
            authorization="Bearer made-up",
            **{"x-key": "made-up", "User-Agent": "Private Agent"},
        ),
    )
    first, moved = server.seen[0], server.seen[1]
    assert first.headers["x-key"] == "made-up" and first.headers["authorization"]
    assert moved.url.host == "mirror.example"
    assert "x-key" not in moved.headers and "authorization" not in moved.headers
    assert first.headers["user-agent"] == "Private Agent"
    assert moved.headers["user-agent"] == dash_module.USER_AGENT
    assert all(r.headers["user-agent"] == dash_module.USER_AGENT for r in server.seen[1:])


@pytest.mark.anyio
@pytest.mark.parametrize(
    "answer,kind,reason",
    [
        (503, "error", "HTTP 503"),
        (httpx.ConnectError("refused"), "error", "ConnectError"),
        (httpx.ReadTimeout("slow"), "timeout", "ReadTimeout"),
        (404, "failed", "HTTP 404"),
        (410, "expired", "HTTP 410"),
    ],
)
async def test_a_manifest_s_failure_is_told_as_a_direct_link_s_would_be(
    tmp_path: Path, answer: int | Exception, kind: str, reason: str
) -> None:
    server = Server(dash_audio("unit-manifest-fails", 6))
    server.manifest = answer
    with pytest.raises(DashError) as failed:
        await joined(Dash(tmp_path, FFMPEG), link(server))
    assert (failed.value.kind, str(failed.value)) == (kind, reason)


@pytest.mark.anyio
@pytest.mark.parametrize("at", ["manifest", "segment"])
async def test_a_manifest_or_segment_that_says_sign_in_is_told_so_with_its_page(
    tmp_path: Path, at: str
) -> None:
    """A 503 that says the add-on's operator must sign in is no error of the add-on's: the
    join says so, with the page it named, and does not ask again (a plain 503 is an error,
    asked twice)."""
    server = Server(dash_audio(f"unit-sign-in-{at}", 6))
    server.signed_out = at
    with pytest.raises(DashError) as failed:
        await joined(Dash(tmp_path, FFMPEG), link(server))
    assert (failed.value.kind, failed.value.url) == ("sign_in", SIGN_IN_PAGE)
    hosts = [r.url.host for r in server.seen]
    if at == "manifest":
        assert hosts == ["manifests.example"]
    else:
        media = [r for r in server.seen if r.url.host == "cdn.example" and "init" not in r.url.path]
        assert len({str(r.url) for r in media}) == len(media)  # (none asked again)


@pytest.mark.anyio
async def test_a_later_request_s_deadline_keeps_a_join_going(tmp_path: Path) -> None:
    """A probe's short time starts the join; the play that waits for it has more."""
    server = Server(dash_audio("unit-extended", 6))
    server.delay = 0.2  # the manifest and four segments, one after another: about 1 s
    outcomes: list[Any] = []
    async with anyio.create_task_group() as background:

        def spawn(work: Callable[[], Coroutine[Any, Any, None]]) -> bool:
            background.start_soon(work)
            return True

        joiner = Dash(tmp_path, FFMPEG, spawn=spawn)
        the_link = link(server)

        async def probe() -> None:
            with anyio.move_on_after(0.4):
                await joined(joiner, the_link, deadline=0.3)

        async def play() -> None:
            await anyio.sleep(0.1)
            outcomes.append(await joined(joiner, the_link, deadline=30.0))

        async with anyio.create_task_group() as group:
            group.start_soon(probe)
            group.start_soon(play)
    assert isinstance(outcomes[0], Joined) and outcomes[0].path.exists()
    assert len([r for r in server.seen if r.url.host == "manifests.example"]) == 1


@pytest.mark.anyio
async def test_no_join_while_shijhon_stops(tmp_path: Path) -> None:
    joiner = Dash(tmp_path, FFMPEG, spawn=lambda work: False)
    with pytest.raises(DashError, match="stopping"):
        await joined(joiner, link(Server(dash_audio("unit-stopping", 6))), deadline=30.0)
    assert joiner._jobs == {}


@pytest.mark.anyio
async def test_a_join_outlives_the_request_that_started_it(tmp_path: Path) -> None:
    server = Server(dash_audio("unit-outlives", 6))
    server.delay = 0.2
    async with anyio.create_task_group() as background:

        def spawn(work: Callable[[], Coroutine[Any, Any, None]]) -> bool:
            background.start_soon(work)
            return True

        joiner = Dash(tmp_path, FFMPEG, spawn=spawn)
        the_link = link(server)
        with anyio.move_on_after(0.3):  # the client leaves while the segments come
            await joined(joiner, the_link)
        assert joiner._files == {}
        with anyio.fail_after(10):
            while not joiner._files:  # noqa: ASYNC110 (the background's join: no event)
                await anyio.sleep(0.05)
    kept = next(iter(joiner._files.values()))
    assert kept.path.exists() and kept.seconds == pytest.approx(6.0, abs=0.05)
    left = [p.name async for p in anyio.Path(tmp_path).iterdir()]
    assert not [name for name in left if name.startswith(".")]  # no part left


@pytest.mark.anyio
async def test_a_join_goes_on_up_to_the_wait_cap_and_then_leaves_nothing(tmp_path: Path) -> None:
    """The request gives up after 0.3 s; its join goes on for the wait cap (1 s) - not to
    its end (the segments' delay) - and then leaves nothing behind."""
    server = Server(dash_audio("unit-capped", 6))
    server.delay = 0.6  # the manifest, the init segment, the segments: about 1.8 s
    async with anyio.create_task_group() as background:

        def spawn(work: Callable[[], Coroutine[Any, Any, None]]) -> bool:
            background.start_soon(work)
            return True

        joiner = Dash(tmp_path, FFMPEG, spawn=spawn)
        started = anyio.current_time()
        with anyio.move_on_after(0.3):
            await joined(joiner, link(server), deadline=0.3, lasting=1.0)
        assert joiner.joining("k" * 64)
        with anyio.fail_after(5):
            while joiner.joining("k" * 64):  # noqa: ASYNC110 (the background's join)
                await anyio.sleep(0.02)
        assert 0.9 < anyio.current_time() - started < 1.6
    assert joiner._files == {} and [p async for p in anyio.Path(tmp_path).iterdir()] == []


@pytest.mark.anyio
async def test_a_join_is_as_urgent_as_the_requests_waiting_for_it(tmp_path: Path) -> None:
    """Started by warm-ahead: background work; a play waits: the play's; nobody waits:
    background work again."""
    server = Server(dash_audio("unit-urgency", 6))
    server.delay = 0.3
    levels: list[int] = []
    async with anyio.create_task_group() as background:

        def spawn(work: Callable[[], Coroutine[Any, Any, None]]) -> bool:
            background.start_soon(work)
            return True

        joiner = Dash(tmp_path, FFMPEG, spawn=spawn)
        the_link = link(server)

        async def waiting(level: int, seconds: float) -> None:
            with pacing.urgent(level), anyio.move_on_after(seconds):
                await joined(joiner, the_link, deadline=seconds, lasting=10.0)

        async def watch() -> None:
            await anyio.sleep(0.1)
            job = joiner._jobs["k" * 64]
            levels.append(job.urgency.level)  # warm-ahead's alone
            await anyio.sleep(0.2)
            levels.append(job.urgency.level)  # a play's too
            await anyio.sleep(0.3)
            levels.append(job.urgency.level)  # neither waits any longer

        async with anyio.create_task_group() as group:
            group.start_soon(waiting, pacing.WARM, 0.2)
            group.start_soon(watch)
            await anyio.sleep(0.15)
            group.start_soon(waiting, pacing.PLAY, 0.3)
    assert levels == [pacing.WARM, pacing.PLAY, pacing.WARM]
    assert len(joiner._files) == 1  # (joined in the end, nobody waiting)


def spawning(background: anyio.abc.TaskGroup) -> Callable[..., bool]:
    def spawn(work: Callable[[], Coroutine[Any, Any, None]]) -> bool:
        background.start_soon(work)
        return True

    return spawn


async def one(
    joiner: Dash, name: str, urgency: int | pacing.Urgency, servers: dict[str, Server]
) -> None:
    """A join of its own (the key ``name``), from a server of its own, at ``urgency``."""
    server = servers[name] = Server(dash_audio("unit-turns", 6))
    server.delay = 0.1
    the_link = Link(name * 64, MANIFEST, {}, link(server).http, None, "Made-up")
    with pacing.urgent(urgency):
        await joined(joiner, the_link)


@pytest.mark.anyio
async def test_only_so_many_joins_at_once_besides_the_songs_being_played(tmp_path: Path) -> None:
    """One at a time: a warm-ahead's join runs; another warm-ahead's waits; a play's starts
    at once (and counts); a fetch ahead's waits, and goes before the warm-ahead's."""
    servers: dict[str, Server] = {}
    async with anyio.create_task_group() as background:
        joiner = Dash(tmp_path, FFMPEG, spawn=spawning(background))
        joiner.joins_at_once = 1
        async with anyio.create_task_group() as group:
            group.start_soon(one, joiner, "a", pacing.WARM, servers)
            await anyio.sleep(0.03)
            group.start_soon(one, joiner, "b", pacing.WARM, servers)
            await anyio.sleep(0.03)
            group.start_soon(one, joiner, "c", pacing.PLAY, servers)
            await anyio.sleep(0.03)
            group.start_soon(one, joiner, "d", pacing.QUEUED, servers)
            await anyio.sleep(0.03)
            assert joiner._turns.taken == 2 and len(joiner._jobs) == 4
    times = {name: server.times for name, server in servers.items()}
    assert min(times["c"]) < max(times["a"])  # not held back
    assert min(times["d"]) > max(max(times["a"]), max(times["c"]))
    assert min(times["b"]) > max(times["d"])


@pytest.mark.anyio
async def test_a_request_raised_to_the_song_being_played_takes_its_join_along(
    tmp_path: Path,
) -> None:
    """A warm-ahead waits for its join, which waits for its turn; the client reports the
    song as playing: the join starts at once."""
    servers: dict[str, Server] = {}
    warm = pacing.Urgency(pacing.WARM)
    async with anyio.create_task_group() as background:
        joiner = Dash(tmp_path, FFMPEG, spawn=spawning(background))
        joiner.joins_at_once = 1
        async with anyio.create_task_group() as group:
            group.start_soon(one, joiner, "a", pacing.WARM, servers)
            await anyio.sleep(0.03)
            group.start_soon(one, joiner, "b", warm, servers)
            await anyio.sleep(0.03)
            assert joiner._turns.taken == 1 and servers["b"].seen == []
            warm.raise_to(pacing.PLAY)
            await anyio.sleep(0.03)
            assert joiner._turns.taken == 2
    times = {name: server.times for name, server in servers.items()}
    assert min(times["b"]) < max(times["a"])


@pytest.mark.anyio
async def test_a_request_whose_time_ran_out_is_told_whether_its_join_goes_on(
    tmp_path: Path,
) -> None:
    joiner = Dash(tmp_path, FFMPEG)
    now = anyio.current_time()
    joiner._jobs["a" * 64] = _Job(anyio.CancelScope(deadline=now + 10))
    joiner._jobs["b" * 64] = _Job(anyio.CancelScope(deadline=now + 0.5))  # it ends now
    assert joiner.outlasts("a" * 64) == "first" and joiner.outlasts("a" * 64) == "again"
    assert joiner.outlasts("b" * 64) is None and joiner.outlasts("c" * 64) is None
    kept(joiner, "c" * 64, tmp_path, 10)  # joined a moment ago
    assert joiner.outlasts("c" * 64) == "kept"


@pytest.mark.anyio
async def test_a_join_past_its_deadline_is_a_timeout_and_leaves_nothing(tmp_path: Path) -> None:
    server = Server(dash_audio("unit-deadline", 6))
    server.delay = 0.5
    joiner = Dash(tmp_path, FFMPEG)
    with pytest.raises(DashError) as failed:
        await joined(joiner, link(server), deadline=0.8)
    assert failed.value.kind == "timeout"
    assert [p async for p in anyio.Path(tmp_path).iterdir()] == []


@pytest.mark.anyio
async def test_a_remux_that_fails_is_an_error_and_ffmpeg_is_killed_when_canceled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(data: bytes, kind: str) -> Any:
        raise dash_module.native.Unsupported("audio of another kind")

    # (Audio a native file is not written of: copied out by ffmpeg.)
    monkeypatch.setattr(dash_module.native, "read_init", refused)
    server = Server(dash_audio("unit-remux", 6))
    with pytest.raises(DashError, match="could not be remuxed") as failed:
        await joined(Dash(tmp_path, shutil.which("false") or "false"), link(server))
    assert failed.value.kind == "error"
    started = time.monotonic()
    with anyio.move_on_after(0.3):
        await _process(["sleep", "30"], 60)
    assert time.monotonic() - started < 2  # killed and waited for, not left running


def kept(joiner: Dash, key: str, folder: Path, size: int) -> Joined:
    path = folder / f"{key[:24]}-{'0' * 32}.flac"
    path.write_bytes(b"x" * size)
    entry = Joined(path, size, '"e"', "audio/flac", 1.0)
    joiner._keep(key, entry)
    return entry


@pytest.mark.anyio
async def test_past_the_size_the_least_recently_used_go_never_the_newest_or_one_being_read(
    tmp_path: Path,
) -> None:
    now = [0.0]
    joiner = Dash(tmp_path, FFMPEG, max_bytes=250, clock=lambda: now[0])

    def later(key: str, size: int) -> Joined:
        now[0] += 10  # (past the moment a file just joined is kept for its waiters)
        return kept(joiner, key, tmp_path, size)

    first = later("a" * 64, 100)
    second = later("b" * 64, 100)
    reading = joiner.body(first, 0, 9)  # a request reads the oldest
    third = later("c" * 64, 100)  # 300 > 250: the oldest not being read
    assert list(joiner._files) == ["a" * 64, "c" * 64]
    assert first.path.exists() and not second.path.exists()
    assert joiner._kept("a" * 64) is first  # (used: the newest but one now)
    fourth = later("d" * 64, 400)  # larger than the size on its own
    assert list(joiner._files) == ["a" * 64, "d" * 64] and not third.path.exists()
    chunks = [chunk async for chunk in reading]  # read to its end: closed
    assert chunks == [b"x" * 10]
    later("e" * 64, 10)
    assert list(joiner._files) == ["e" * 64] and not first.path.exists()
    assert not fourth.path.exists()


def test_a_file_just_joined_is_not_pushed_out_before_its_waiters_take_it(tmp_path: Path) -> None:
    now = [0.0]
    joiner = Dash(tmp_path, FFMPEG, max_bytes=0, clock=lambda: now[0])
    first = kept(joiner, "a" * 64, tmp_path, 100)
    now[0] += 1
    kept(joiner, "b" * 64, tmp_path, 100)  # another join's, a moment later: both kept
    assert list(joiner._files) == ["a" * 64, "b" * 64] and first.path.exists()
    now[0] += 10
    kept(joiner, "c" * 64, tmp_path, 100)
    assert list(joiner._files) == ["c" * 64] and not first.path.exists()


@pytest.mark.anyio
async def test_a_file_replaced_while_it_is_read_goes_when_its_reader_is_done(
    tmp_path: Path,
) -> None:
    joiner = Dash(tmp_path, FFMPEG)
    old = kept(joiner, "a" * 64, tmp_path, 10)
    reading = joiner.body(old, 0, 4)
    new_path = tmp_path / f"{'a' * 24}-{'1' * 32}.flac"
    new_path.write_bytes(b"y" * 10)
    joiner._keep("a" * 64, Joined(new_path, 10, '"f"', "audio/flac", 1.0))
    assert old.path.exists() and old.gone
    await reading.aclose()
    assert not old.path.exists() and new_path.exists()


def test_what_a_stop_left_behind_goes_at_start(tmp_path: Path) -> None:
    for name in (
        f".{'a' * 32}.part",
        f".{'b' * 32}.m4a",
        f"{'c' * 24}-{'d' * 32}.flac",
        f"{'c' * 24}-{'e' * 32}.mp3",
    ):
        (tmp_path / name).write_bytes(b"x")
    (tmp_path / "notes.txt").write_text("not a join's")
    assert Dash(tmp_path, FFMPEG).clear() == 4
    assert [p.name for p in tmp_path.iterdir()] == ["notes.txt"]
    assert Dash(tmp_path / "missing", FFMPEG).clear() == 0


def test_ffmpeg_is_looked_for_on_the_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dash_module.shutil, "which", lambda name: None)
    assert dash_module.ffmpeg_path() is None


# --- served at once ---------------------------------------------------------------------


async def served(joiner: Dash, the_link: Link, deadline: float = 30.0) -> Stream:
    return await joiner.served(
        the_link,
        quality=("any", "lossless"),
        at_once=4,
        seconds=6.0,
        tolerance=1.0,
        deadline=time.monotonic() + deadline,
        lasting=30.0,
        limited=lambda named: None,
    )


async def read(joiner: Dash, stream: Stream, first: int = 0, last: int | None = None) -> bytes:
    body = joiner.stream_body(stream, first, stream.file.size - 1 if last is None else last)
    try:
        return b"".join([chunk async for chunk in body])
    finally:
        await body.aclose()


@pytest.mark.anyio
async def test_a_file_served_at_once_is_its_segments_audio_as_a_native_file(
    tmp_path: Path,
) -> None:
    """Each segment's first bytes (one range each) before the first byte; the file is a
    native FLAC of the segments' audio, its tag Shijhon's own."""
    folder = dash_audio("unit-served", 6)
    server = Server(folder)
    the_link = link(server, authorization="Bearer made-up")
    async with anyio.create_task_group() as group:
        joiner = Dash(tmp_path, FFMPEG, spawn=group.start_soon)
        stream = await served(joiner, the_link)
        data = await read(joiner, stream)
        with anyio.fail_after(5):
            while not stream.file.complete:  # noqa: ASYNC110
                await anyio.sleep(0.01)
    assert data.startswith(b"fLaC") and stream.file.native and stream.file.form is None
    assert stream.file.path.read_bytes() == data and stream.file.content_type == "audio/flac"
    assert stream.file.etag.startswith('"sf-')
    scans = [r for r in server.seen if r.headers.get("range") == f"bytes=0-{PREFIX - 1}"]
    assert len(scans) == 3
    cdn = [r for r in server.seen if r.url.host == "cdn.example"]
    assert all("authorization" not in r.headers for r in cdn)  # (the link's origin only)
    # Asked for again: the kept file, nothing fetched.
    server.seen.clear()
    assert await served(joiner, the_link) is stream and server.seen == []


@pytest.mark.anyio
@pytest.mark.parametrize("answer", ["whole", "unknown-total"])
async def test_segments_that_tell_no_size_are_joined_instead(tmp_path: Path, answer: str) -> None:
    """A probe answered with the whole segment (200), or with a range of no stated total."""
    server = Server(dash_audio("unit-sizeless", 6))
    server.ranges = answer != "whole"
    server.span = "bytes 0-0/*" if answer == "unknown-total" else None
    async with anyio.create_task_group() as group:
        joiner = Dash(tmp_path, FFMPEG, spawn=group.start_soon)
        with pytest.raises(DashError) as failed:
            await served(joiner, link(server))
        assert failed.value.kind == "whole"
        server.seen.clear()
        with pytest.raises(DashError):  # remembered: not planned again
            await served(joiner, link(server))
        assert server.seen == []
        joined_file = await joined(joiner, link(server))
        assert joined_file.content_type == "audio/flac"


@pytest.mark.anyio
async def test_a_file_being_read_is_not_pushed_out_the_newest_never(tmp_path: Path) -> None:
    async with anyio.create_task_group() as group:
        joiner = Dash(tmp_path, FFMPEG, max_bytes=1, spawn=group.start_soon)
        first_link = link(Server(dash_audio("unit-evict-1", 6)))
        first = await served(joiner, first_link)
        body = joiner.stream_body(first, 0, 9)  # a reader holds it
        with anyio.fail_after(5):
            while not first.file.complete:  # noqa: ASYNC110
                await anyio.sleep(0.01)
        other = link(Server(dash_audio("unit-evict-2", 6)))
        other = Link("o" * 64, other.url, other.headers, other.http, None, "Made-up")
        dash_module.FRESH_SECONDS, fresh = 0.0, dash_module.FRESH_SECONDS
        try:
            second = await served(joiner, other)
            assert first.key in joiner._served and second.key in joiner._served
            await body.aclose()
            with anyio.fail_after(5):
                while not second.file.complete:  # noqa: ASYNC110
                    await anyio.sleep(0.01)
            joiner._evict(second.file)
            assert first.key not in joiner._served and not first.file.path.exists()
            assert second.key in joiner._served  # the newest, whatever its size
        finally:
            dash_module.FRESH_SECONDS = fresh


@pytest.mark.anyio
async def test_a_file_dropped_while_its_fill_goes_on_is_planned_again(tmp_path: Path) -> None:
    """(Its planning is over: a request after the drop plans anew, at once.)"""
    server = Server(dash_audio("unit-dropped", 6))
    server.segment_delay = 0.5
    the_link = link(server)
    async with anyio.create_task_group() as group:
        joiner = Dash(tmp_path, FFMPEG, spawn=group.start_soon)
        stream = await served(joiner, the_link)
        assert stream.job is not None
        job = stream.job
        joiner._drop(stream)  # (as a newer link to another file drops it)
        assert job.scope.cancel_called  # its fill ends
        with anyio.fail_after(5):
            again = await served(joiner, the_link)
        assert again is not stream and again.file.etag == stream.file.etag
        group.cancel_scope.cancel()


@pytest.mark.anyio
async def test_another_link_is_taken_only_when_the_segments_own_one_stops(
    tmp_path: Path,
) -> None:
    server = Server(dash_audio("unit-spare", 6))
    server.segment_delay = 0.2
    first = link(server)
    other = Link(first.key, MANIFEST + "&other=1", {}, first.http, None, "Made-up")
    async with anyio.create_task_group() as group:
        joiner = Dash(tmp_path, FFMPEG, spawn=group.start_soon)
        stream = await served(joiner, first)
        assert await served(joiner, other) is stream and stream.spare is other
        with anyio.fail_after(5):
            while not stream.file.complete:  # noqa: ASYNC110
                await anyio.sleep(0.01)
        group.cancel_scope.cancel()
    manifests = [r for r in server.seen if r.url.host == "manifests.example"]
    assert len(manifests) == 1  # the first link worked: the other's manifest never read
    assert stream.link is first


@pytest.mark.anyio
async def test_a_segment_over_the_size_limit_refuses_the_manifest_before_any_audio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dash_module, "MAX_SEGMENT_BYTES", 1000)
    server = Server(dash_audio("unit-oversize", 6))
    async with anyio.create_task_group() as group:
        joiner = Dash(tmp_path, FFMPEG, spawn=group.start_soon)
        with pytest.raises(DashError) as failed:
            await served(joiner, link(server))
    assert failed.value.kind == "unsupported"
    fetched = [r for r in server.seen if r.url.host == "cdn.example" and "range" not in r.headers]
    assert [r.url.path.rsplit("/", 1)[1] for r in fetched] == ["init-stream2.m4s"]
    assert not [p.name for p in tmp_path.iterdir()]  # noqa: ASYNC240 (no file made)


@pytest.mark.anyio
async def test_a_request_timed_out_on_a_file_being_fetched_is_told_it_goes_on(
    tmp_path: Path,
) -> None:
    server = Server(dash_audio("unit-outlasts", 6))
    server.segment_delay = 0.5
    async with anyio.create_task_group() as group:
        joiner = Dash(tmp_path, FFMPEG, spawn=group.start_soon)
        stream = await served(joiner, link(server))
        assert joiner.outlasts(stream.key) == "first"  # not complete: its fill goes on
        assert joiner.outlasts(stream.key) == "again"
        with anyio.fail_after(5):
            while not stream.file.complete:  # noqa: ASYNC110
                await anyio.sleep(0.01)
        assert joiner.outlasts(stream.key) == "kept"
        group.cancel_scope.cancel()


@pytest.mark.anyio
@pytest.mark.parametrize("changed", [False, True, "missing", "weak", "transient"])
async def test_a_segment_keeps_its_probed_etag(tmp_path: Path, changed: bool | str) -> None:
    server = Server(dash_audio("unit-validator", 6))

    counts: dict[str, int] = {}

    async def handle(request: httpx.Request) -> httpx.Response:
        response = await server.handle(request)
        if request.url.host == "cdn.example":
            probe = "range" in request.headers  # (a segment's first bytes, its size)
            response.headers["etag"] = '"original"' if probe or not changed else '"changed"'
            if not probe:
                counts[request.url.path] = counts.get(request.url.path, 0) + 1
                if changed == "missing":
                    response.headers.pop("etag", None)
                elif changed == "weak":
                    response.headers["etag"] = 'W/"different"'
                elif changed == "transient" and counts[request.url.path] > 1:
                    response.headers["etag"] = '"original"'
            if (
                changed is True
                and not probe
                and not request.url.path.rsplit("/", 1)[1].startswith("init")
            ):
                data = response.content
                return httpx.Response(
                    200, content=data[:-1] + bytes([data[-1] ^ 1]), headers=response.headers
                )
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        the_link = Link("k" * 64, MANIFEST, {}, http, None, "Made-up")
        async with anyio.create_task_group() as group:
            joiner = Dash(tmp_path, FFMPEG, spawn=group.start_soon)
            stream = await served(joiner, the_link)
            assert stream.file.validators[0] == '"original"'
            if changed in (True, "missing", "weak"):
                # (Another tag, or none where its first bytes had one: not shown to be the
                # segment that was read.)
                with pytest.raises(httpx.ReadError, match="segment changed"):
                    await read(joiner, stream)
                assert stream.file.fetched == 0 and not stream.file.complete
            else:
                assert await read(joiner, stream)
                assert stream.file.complete
            group.cancel_scope.cancel()


@pytest.mark.anyio
@pytest.mark.parametrize("new_tags", ["same", "other", "none", "tagless"])
async def test_a_renewed_link_goes_on_only_with_segments_shown_to_be_the_same(
    tmp_path: Path, new_tags: str
) -> None:
    """The segments' link expires while the file is fetched, and a newer link is on
    another CDN. The file goes on there only when every segment has the same
    size and the strong ETag it had ("same"); another ETag, or none where there was one,
    is another file - dropped, never served on under its ETag; and a file whose segments
    had no strong ETag ("tagless") is not continued on another link."""
    server = Server(dash_audio("unit-relink-validator", 6))
    segments = anyio.Event()
    stale = False

    async def handle(request: httpx.Request) -> httpx.Response:
        response = await server.handle(request)
        if request.url.host in ("manifests.example", "mirror.example"):
            text = response.text
            if request.url.params.get("new"):
                text = text.replace(CDN, "https://other-cdn.example/seg/")
            return httpx.Response(200, text=text)
        probe = "range" in request.headers  # (a segment's first bytes, its size)
        if not probe and not request.url.path.rsplit("/", 1)[1].startswith("init"):
            await segments.wait()
            if stale and request.url.host == "cdn.example":
                return httpx.Response(410)
        name = request.url.path.rsplit("/", 1)[1]
        newer = request.url.host == "other-cdn.example"
        if new_tags != "tagless" and not (newer and new_tags == "none"):
            changed = newer and new_tags == "other"
            response.headers["etag"] = f'"{"changed" if changed else "seg"}-{name}"'
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        first = Link("k" * 64, MANIFEST, {}, http, None, "Made-up")
        newer = Link(first.key, MANIFEST + "&new=1", {}, http, None, "Made-up")
        async with anyio.create_task_group() as group:
            joiner = Dash(tmp_path, FFMPEG, spawn=group.start_soon)
            stream = await served(joiner, first)
            etag = stream.file.etag
            assert await served(joiner, newer) is stream
            stale = True
            segments.set()
            if new_tags == "same":
                assert await read(joiner, stream)
                assert stream.file.complete and stream.link is newer
                assert stream.file.etag == etag
            else:
                with pytest.raises(httpx.ReadError):
                    await read(joiner, stream)
                assert not stream.file.complete and stream.name not in joiner._served
            group.cancel_scope.cancel()


# --- review findings (G5) -----------------------------------------------------------------

RECIPE = finalform.Recipe(json.dumps({"title": ["Made-up"], "shijhon_ref": ["demo:1"]}))


async def tagged(joiner: Dash, the_link: Link, recipe: finalform.Recipe | None = RECIPE,
                 *, any_file: bool = False) -> Stream:  # fmt: skip
    async def wanted() -> tuple[finalform.Recipe | None, int | None]:
        return recipe, None

    return await joiner.served(
        the_link, quality=("any", "lossless"), at_once=4, seconds=6.0, tolerance=1.0,
        deadline=time.monotonic() + 30, lasting=30.0, limited=lambda named: None,
        wanted=wanted, any_file=any_file,
    )  # fmt: skip


def edited_copy(folder: Path, tmp: Path) -> Path:
    copy = tmp / "dash"
    shutil.copytree(folder, copy)
    return copy


@pytest.mark.anyio
async def test_a_tagged_file_survives_segments_whose_link_expires_at_once(tmp_path: Path) -> None:
    """Several segments of a file with tags (kept under a name of its own) get their old
    link's 410 together: the first takes the new link, the others find it taken - the file
    goes on, never dropped as another one."""
    server = Server(dash_audio("unit-relink-tagged", 6))
    segments, stale = anyio.Event(), False

    async def handle(request: httpx.Request) -> httpx.Response:
        response = await server.handle(request)
        if request.url.host in ("manifests.example", "mirror.example"):
            text = response.text
            if request.url.params.get("new"):
                text = text.replace(CDN, "https://other-cdn.example/seg/")
            return httpx.Response(200, text=text)
        if "range" not in request.headers and "init" not in request.url.path:
            await segments.wait()
            if stale and request.url.host == "cdn.example":
                return httpx.Response(410)
        response.headers["etag"] = f'"seg-{request.url.path.rsplit("/", 1)[1]}"'  # (on both)
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        first = Link("k" * 64, MANIFEST, {}, http, None, "Made-up")
        newer = Link(first.key, MANIFEST + "&new=1", {}, http, None, "Made-up")
        async with anyio.create_task_group() as group:
            joiner = Dash(tmp_path, FFMPEG, spawn=group.start_soon)
            stream = await tagged(joiner, first)
            assert stream.name != stream.key and stream.file.form is not None
            assert await tagged(joiner, newer) is stream
            stale = True
            segments.set()
            assert await read(joiner, stream)
            assert stream.file.complete and joiner._served.get(stream.name) is stream
            group.cancel_scope.cancel()


@pytest.mark.anyio
async def test_a_list_of_files_and_byte_ranges_reads_each_in_its_own_place(
    tmp_path: Path,
) -> None:
    """A segment list mixing a segment file and segments stored after an init segment in a
    bundle: each segment's first bytes are asked for where it is, its size the range's."""
    folder = edited_copy(dash_audio("unit-mixed", 6, "list"), tmp_path)
    init = (folder / "init-stream2.m4s").read_bytes()
    chunks = [(folder / f"chunk-stream2-0000{n}.m4s").read_bytes() for n in (1, 2, 3)]
    (folder / "bundle2.mp4").write_bytes(init + chunks[1] + chunks[2])
    second = (len(init), len(init) + len(chunks[1]) - 1)
    third = (second[1] + 1, second[1] + len(chunks[2]))
    manifest = (folder / "out.mpd").read_text()
    for number, (a, b) in ((2, second), (3, third)):
        manifest = manifest.replace(
            f'<SegmentURL media="chunk-stream2-0000{number}.m4s" />',
            f'<SegmentURL media="bundle2.mp4" mediaRange="{a}-{b}" />',
        )
    (folder / "out.mpd").write_text(manifest.replace('sourceURL="', f'sourceURL="{CDN}'))
    server = Server(folder)
    async with anyio.create_task_group() as group:
        joiner = Dash(tmp_path / "files", FFMPEG, spawn=group.start_soon)
        stream = await served(joiner, link(server))
        data = await read(joiner, stream)
        group.cancel_scope.cancel()
    assert stream.file.native and stream.shape is not None
    assert stream.shape.sizes == tuple(len(chunk) for chunk in chunks)
    assert pcm_of(data) == pcm_of(tone(frequency_for("unit-mixed"), 6, "flac").read_bytes())


def with_gap(segment: bytes) -> bytes:
    """A segment whose decode time is one tick later than the one before ends."""
    data = bytearray(segment)
    at = segment.index(b"tfdt") + 4
    if data[at] == 1:
        struct.pack_into(">Q", data, at + 4, struct.unpack_from(">Q", data, at + 4)[0] + 1)
    else:
        struct.pack_into(">I", data, at + 4, struct.unpack_from(">I", data, at + 4)[0] + 1)
    return bytes(data)


@pytest.mark.anyio
async def test_segments_a_native_file_is_not_written_of_are_joined_and_served_as_before(
    tmp_path: Path,
) -> None:
    """Each segment is a valid one, but they do not follow each other (a one-tick gap):
    the join copies the audio out by ffmpeg, and at once today's MP4 is served."""
    folder = edited_copy(dash_audio("unit-gap", 6), tmp_path)
    name = folder / "chunk-stream2-00002.m4s"
    name.write_bytes(with_gap(name.read_bytes()))
    joiner = Dash(tmp_path / "joined", FFMPEG)
    found = await joined(joiner, link(Server(folder)))
    assert found.content_type == "audio/flac" and found.form is None
    async with anyio.create_task_group() as group:
        other = Dash(tmp_path / "at-once", FFMPEG, spawn=group.start_soon)
        stream = await served(other, link(Server(folder)))
        assert not stream.file.native and stream.file.content_type == "audio/mp4"
        group.cancel_scope.cancel()


@pytest.mark.anyio
async def test_a_play_without_tags_gets_the_plain_file_and_a_library_fetch_any(
    tmp_path: Path,
) -> None:
    server = Server(dash_audio("unit-plain", 6))
    async with anyio.create_task_group() as group:
        joiner = Dash(tmp_path, FFMPEG, spawn=group.start_soon)
        with_tags = await tagged(joiner, link(server))
        assert with_tags.file.form is not None
        plain = await tagged(joiner, link(server), None)  # (a play whose tags were not had)
        assert plain is not with_tags and plain.file.form is None and plain.tags is None
        assert plain.owner is not with_tags.owner  # (an acquisition of its own)
        assert await tagged(joiner, link(server), None, any_file=True) in (plain, with_tags)
        group.cancel_scope.cancel()


@pytest.mark.anyio
async def test_segments_of_several_fragments_keep_the_mp4_whatever_the_first_range(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dash_module.native, "PREFIX", 1 << 20)  # (all of each in one range)
    server = Server(dash_audio("unit-frag", 6, mix="frag"))
    async with anyio.create_task_group() as group:
        joiner = Dash(tmp_path, FFMPEG, spawn=group.start_soon)
        stream = await served(joiner, link(server))
        assert not stream.file.native
        group.cancel_scope.cancel()


@pytest.mark.anyio
async def test_a_join_that_fails_after_its_file_was_begun_leaves_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dash_module, "_length", lambda path, kind: None)
    joiner = Dash(tmp_path, FFMPEG)
    with pytest.raises(DashError):
        await joined(joiner, link(Server(dash_audio("unit-leftover", 6))))
    assert [p.name for p in tmp_path.iterdir()] == []  # noqa: ASYNC240


@pytest.mark.anyio
async def test_a_play_without_tags_never_gets_a_tagged_join(tmp_path: Path) -> None:
    """A join with tags is kept; a play without tags then gets a join of its own without
    them, and a fetch for the library takes the file there is."""
    server = Server(dash_audio("unit-plain-join", 6))
    joiner = Dash(tmp_path, FFMPEG)

    async def join(recipe: finalform.Recipe | None, any_file: bool = False) -> Joined:
        return await joiner.joined(
            link(server), quality=("any", "lossless"), at_once=4, seconds=6.0, tolerance=1.0,
            deadline=time.monotonic() + 30, limited=lambda named: None, recipe=recipe,
            any_file=any_file,
        )  # fmt: skip

    with_tags = await join(RECIPE)
    assert with_tags.form is not None
    plain = await join(None)
    assert plain is not with_tags and plain.form is None
    assert await join(None, any_file=True) in (plain, with_tags)


def edited(folder: Path, tmp: Path, seconds: int) -> Path:
    """A copy of the fixture whose FLAC init segment's edit lasts ``seconds``."""
    copy = edited_copy(folder, tmp)
    init = copy / "init-stream1.m4s"  # (AAC 320: an M4A copies the edit)
    raw = bytearray(init.read_bytes())
    mvhd = raw.index(b"mvhd") + 4
    movie = struct.unpack_from(">I", raw, mvhd + (20 if raw[mvhd] == 1 else 12))[0]
    elst = raw.index(b"elst") + 4
    struct.pack_into(">I", raw, elst + 8, seconds * movie)
    init.write_bytes(bytes(raw))
    return copy


@pytest.mark.anyio
@pytest.mark.parametrize("catalog", [6.0, 2.0])
async def test_an_edit_that_shows_a_preview_is_one(tmp_path: Path, catalog: float) -> None:
    """Segments of six seconds whose edit shows two: a preview of a six-second song - not
    joined, not served at once -, and a two-second song as it is."""
    folder = edited(dash_audio("unit-edit-preview", 6), tmp_path, 2)
    quality = ("320", "320")

    async def join() -> Joined:
        return await Dash(tmp_path / "joined", FFMPEG).joined(
            link(Server(folder)), quality=quality, at_once=4, seconds=catalog, tolerance=1.0,
            deadline=time.monotonic() + 30, limited=lambda named: None,
        )  # fmt: skip

    async def at_once(joiner: Dash) -> Stream:
        return await joiner.served(
            link(Server(folder)), quality=quality, at_once=4, seconds=catalog, tolerance=1.0,
            deadline=time.monotonic() + 30, lasting=30.0, limited=lambda named: None,
        )  # fmt: skip

    async with anyio.create_task_group() as group:
        joiner = Dash(tmp_path / "at-once", FFMPEG, spawn=group.start_soon)
        if catalog > 2.0 + 1.0:
            with pytest.raises(DashError) as refused:
                await join()
            assert refused.value.kind == "short"
            with pytest.raises(DashError) as also:
                await at_once(joiner)
            assert also.value.kind == "short"
        else:
            found = await join()  # (a song as long as its edit shows it)
            assert found.seconds == pytest.approx(2.0, abs=0.05)
            stream = await at_once(joiner)
            assert stream.file.native and stream.seconds == pytest.approx(2.0, abs=0.05)
        group.cancel_scope.cancel()


@pytest.mark.anyio
async def test_more_samples_than_a_native_file_takes_stop_its_scans_early(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Segments each acceptable, more samples in all than the limit: the join copies the
    audio out by ffmpeg, and at once today's MP4 is served."""
    # (Fewer than the 6 s of FLAC hold whatever ffmpeg made them: 58 frames by 6.1, 259 by
    # 9.0.)
    monkeypatch.setattr(dash_module.native, "MAX_SAMPLES", 20)
    found = await joined(Dash(tmp_path / "joined", FFMPEG), link(Server(dash_audio("unit-cap", 6))))
    assert found.content_type == "audio/flac"
    async with anyio.create_task_group() as group:
        joiner = Dash(tmp_path / "at-once", FFMPEG, spawn=group.start_soon)
        stream = await served(joiner, link(Server(dash_audio("unit-cap", 6))))
        assert not stream.file.native  # (byte ranges of one file: test_K_dash_stream.py)
        group.cancel_scope.cancel()

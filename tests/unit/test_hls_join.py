"""Joins of HLS links (``delivery.dash`` with ``delivery.hls``) behind a mock transport:
fragmented MP4, MPEG-TS, byte ranges, packed audio, MP3, FLAC and Opus copied out as they
are; a master playlist's best audio within the quality range; AES-128 segments decrypted
by a key asked for through the add-on's client; DRM, live playlists and the network
policy's refusals; a broken segment asked for again, a slow one timed out; a join given up
midway leaves no ffmpeg and no file behind."""

from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from mutagen.flac import FLAC
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4
from mutagen.oggopus import OggOpus

from shijhon.delivery import dash as dash_module
from shijhon.delivery.dash import Dash, DashError, Joined, Link
from shijhon.delivery.netpolicy import PolicyDenied
from tests.harness.hls_fixtures import AAC_256, absolute, encrypted, hls_audio, ranged
from tests.harness.hls_fixtures import FLAC as FLAC_PLAYLIST

FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
PLAYLIST = "https://lists.example/t/1/out.m3u8?sig=made-up"
LISTS = "https://lists.example/t/1/"
CDN = "https://cdn.example/seg/"


class Server:
    """The playlists on one origin (their segments and keys on another), the segments
    there. ``edit``: the entry playlist as served; ``faults``: a file's next answers
    (a status, or 0: a connection that breaks); ``delays``: a file's seconds before it
    answers; ``refused``: hosts whose connections the policy refuses."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.seen: list[httpx.Request] = []
        self.edit: dict[str, object] = {}
        self.faults: dict[str, list[int]] = {}
        self.delays: dict[str, float] = {}
        self.refused: set[str] = set()
        self.content_type = "application/vnd.apple.mpegurl"
        self.slowed = anyio.Event()  # a file with a delay was asked for
        self.cap: int | None = None  # a playlist's ranges answered with this many bytes at most
        self.bom = False  # the playlists start with a byte order mark

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        if request.url.host in self.refused:  # (as the policy's transport refuses it)
            try:
                raise PolicyDenied("a made-up address the policy refuses")
            except PolicyDenied as exc:
                raise httpx.ConnectError("refused") from exc
        name = request.url.path.rsplit("/", 1)[1]
        name = "out.m3u8" if name == "play" else name  # (a link that names no playlist)
        if name == "wrong.bin":  # another key
            return httpx.Response(200, content=b"\x00" * 16)
        if delay := self.delays.get(name):
            self.slowed.set()
            await anyio.sleep(delay)
        if faults := self.faults.get(name):
            fault = faults.pop(0)  # (200: answered as it is)
            if fault == 0:
                raise httpx.ReadError("the connection broke")
            if fault != 200:
                return httpx.Response(fault)
        if request.url.host == "lists.example":
            text = (self.folder / name).read_text()
            edit = self.edit.get(name)
            if callable(edit):
                text = edit(text)
            text = absolute(text, CDN) if name != "out.m3u8" or not _master(text) else text
            text = "\ufeff" + text if self.bom else text
            status, body, told = ranged(text.encode(), request.headers.get("range"))
            if self.cap is not None and status == 206 and len(body) > self.cap:
                start, _, total = told["content-range"][6:].partition("/")
                first = int(start.partition("-")[0])
                body = body[: self.cap]
                told["content-range"] = f"bytes {first}-{first + len(body) - 1}/{total}"
            told["content-type"] = self.content_type
            return httpx.Response(status, content=body, headers=told)
        data = (self.folder / name).read_bytes()
        wanted = request.headers.get("range", "")
        if wanted.startswith("bytes="):
            first, _, last = wanted[6:].partition("-")
            start, end = int(first), min(int(last), len(data) - 1)
            return httpx.Response(
                206,
                content=data[start : end + 1],
                headers={"content-range": f"bytes {start}-{end}/{len(data)}"},
            )
        return httpx.Response(200, content=data)


def _master(text: str) -> bool:
    return "#EXT-X-STREAM-INF" in text


def link(server: Server, **headers: str) -> Link:
    http = httpx.AsyncClient(transport=httpx.MockTransport(server.handle))
    return Link("h" * 64, PLAYLIST, headers, http, None, "Made-up")


async def joined(
    joiner: Dash,
    the_link: Link,
    *,
    quality: tuple[str, str] = ("any", "lossless"),
    seconds: float = 6.0,
    deadline: float = 30.0,
    lasting: float = 0.0,
) -> Joined:
    return await joiner.joined(
        the_link,
        quality=quality,
        at_once=4,
        seconds=seconds,
        tolerance=1.0,
        deadline=time.monotonic() + deadline,
        lasting=lasting,
        limited=lambda named: None,
    )


def requests_of(server: Server, host: str) -> list[httpx.Request]:
    return [r for r in server.seen if r.url.host == host]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("layout", "suffix", "reader"),
    [
        ("fmp4", ".m4a", MP4),
        ("ts", ".m4a", MP4),
        ("ranges", ".m4a", MP4),
        ("fmp4-ranges", ".m4a", MP4),
        ("packed", ".m4a", MP4),
        ("mp3", ".mp3", MP3),
        ("flac", ".flac", FLAC),
        ("opus", ".opus", OggOpus),
        ("ac3", ".m4a", MP4),
        ("eac3", ".m4a", MP4),
        ("packed-ac3", ".m4a", MP4),
        ("packed-eac3", ".m4a", MP4),
    ],
)
async def test_each_kind_of_segment_is_joined_into_one_ordinary_file(
    tmp_path: Path, layout: str, suffix: str, reader: type
) -> None:
    server = Server(hls_audio(f"hls-{layout}", 6, layout))
    joiner = Dash(tmp_path, FFMPEG)
    result = await joined(joiner, link(server, authorization="Bearer made-up"))
    assert result.path.suffix == suffix and result.path.stat().st_size == result.size
    audio = reader(result.path)
    assert abs(audio.info.length - 6.0) < 0.3 and abs(result.seconds - 6.0) < 0.3
    if suffix == ".m4a":  # fast start, not fragments
        data = result.path.read_bytes()
        assert data.find(b"moov") < data.find(b"mdat") and b"moof" not in data
    if suffix == ".flac":  # its length told (STREAMINFO's samples)
        assert audio.info.total_samples > 0
    lists, segments = requests_of(server, "lists.example"), requests_of(server, "cdn.example")
    assert len(lists) == 1 and segments
    assert lists[0].headers["authorization"] == "Bearer made-up"
    assert all("authorization" not in r.headers for r in segments)  # (its origin only)
    if "ranges" in layout:
        assert all(r.headers["range"].startswith("bytes=") for r in segments)
    if layout.endswith("ac3"):  # (copied, not converted)
        assert codec(result.path) == layout.removeprefix("packed-")


def codec(path: Path) -> str:
    return subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
         "stream=codec_name", "-of", "default=nw=1:nk=1", str(path)],
        capture_output=True, check=True, text=True,
    ).stdout.strip()  # fmt: skip


def packets(path: Path) -> int:
    return len(
        subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
             "packet=pts", "-of", "csv=p=0", str(path)],
            capture_output=True, check=True, text=True,
        ).stdout.split()
    )  # fmt: skip


@pytest.mark.anyio
@pytest.mark.parametrize("layout", ["ts-parts", "fmp4-parts"])
async def test_a_playlist_in_several_parts_is_refused_before_any_segment(
    tmp_path: Path, layout: str
) -> None:
    """Two parts after a discontinuity (an fMP4 part after an initialization section of its
    own): refused - the next add-on is asked - and nothing of it fetched."""
    server = Server(hls_audio(f"hls-{layout}", 6, layout))
    with pytest.raises(DashError) as failure:
        await joined(Dash(tmp_path, FFMPEG), link(server), seconds=12.0)
    assert failure.value.kind == "unsupported"
    assert "a playlist in several parts" in str(failure.value)
    assert requests_of(server, "cdn.example") == []
    assert [p async for p in anyio.Path(tmp_path).iterdir()] == []


@pytest.mark.anyio
async def test_an_offer_of_a_codec_not_told_is_held_to_the_range_s_kind(tmp_path: Path) -> None:
    """A master's variant that names no codec, the range lossless only: its audio, read
    once joined, is AAC - not in the range, so the next add-on is asked."""
    server = Server(hls_audio("hls-master", 6, "master"))
    server.edit["out.m3u8"] = lambda text: "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=256000\nv_1.m3u8\n"
    with pytest.raises(DashError) as failure:
        await joined(Dash(tmp_path, FFMPEG), link(server), quality=("lossless", "lossless"))
    assert failure.value.kind == "range" and "aac" in str(failure.value)
    result = await joined(Dash(tmp_path / "any", FFMPEG), link(server))
    assert result.path.suffix == ".m4a"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("quality", "wanted", "suffix"),
    [(("any", "lossless"), FLAC_PLAYLIST, ".flac"), (("192", "320"), AAC_256, ".m4a")],
)
async def test_a_master_playlist_s_best_variant_within_the_range_is_joined(
    tmp_path: Path, quality: tuple[str, str], wanted: str, suffix: str
) -> None:
    server = Server(hls_audio("hls-master", 6, "master"))
    result = await joined(Dash(tmp_path, FFMPEG), link(server), quality=quality)
    assert result.path.suffix == suffix
    asked = [r.url.path.rsplit("/", 1)[1] for r in requests_of(server, "lists.example")]
    assert asked == ["out.m3u8", wanted]  # (the variant's playlist on the master's origin)


@pytest.mark.anyio
async def test_no_variant_within_the_range_is_a_range_refusal(tmp_path: Path) -> None:
    server = Server(hls_audio("hls-master", 6, "master"))
    with pytest.raises(DashError) as failure:
        await joined(Dash(tmp_path, FFMPEG), link(server), quality=("320", "320"))
    assert failure.value.kind == "range" and "320 to 320" in str(failure.value)
    assert requests_of(server, "cdn.example") == []


@pytest.mark.anyio
async def test_an_audio_rendition_of_a_master_with_video_is_chosen(tmp_path: Path) -> None:
    folder = hls_audio("hls-master", 6, "master")
    server = Server(folder)
    server.edit["out.m3u8"] = lambda text: (
        "#EXTM3U\n"
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="main",DEFAULT=YES,URI="v_1.m3u8"\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=2000000,CODECS="avc1.4d401f,mp4a.40.2",'
        'RESOLUTION=640x360,AUDIO="aud"\nvideo.m3u8\n'
    )
    result = await joined(Dash(tmp_path, FFMPEG), link(server))
    assert result.path.suffix == ".m4a"
    asked = [r.url.path.rsplit("/", 1)[1] for r in requests_of(server, "lists.example")]
    assert asked == ["out.m3u8", "v_1.m3u8"]  # (never the video's)


@pytest.mark.anyio
async def test_a_media_playlist_offers_no_choice_and_plays_whatever_the_range(
    tmp_path: Path,
) -> None:
    """(Whether a lone media playlist's measured rate should be held to the range is the
    owner's decision: until then it plays.)"""
    server = Server(hls_audio("hls-fmp4", 6, "fmp4"))
    result = await joined(Dash(tmp_path, FFMPEG), link(server), quality=("256", "lossless"))
    assert result.path.suffix == ".m4a"


@pytest.mark.anyio
async def test_with_dash_off_an_hls_playlist_plays_and_a_dash_manifest_does_not(
    tmp_path: Path,
) -> None:
    joiner = Dash(tmp_path, FFMPEG, dash_off="turned off in the settings")
    result = await joined(joiner, link(Server(hls_audio("hls-ts", 6, "ts"))))
    assert result.path.suffix == ".m4a"
    from tests.harness.dash_fixtures import dash_audio
    from tests.unit import test_dash

    with pytest.raises(DashError) as failure:
        await test_dash.joined(joiner, test_dash.link(test_dash.Server(dash_audio("unit-off"))))
    assert failure.value.kind == "failed" and "DASH is off" in str(failure.value)


@pytest.mark.anyio
async def test_without_ffprobe_nothing_is_fetched(tmp_path: Path) -> None:
    server = Server(hls_audio("hls-ts", 6, "ts"))
    joiner = Dash(tmp_path, str(tmp_path / "bin" / "ffmpeg"))  # (no ffprobe beside it)
    joiner.ffprobe = ""
    import shijhon.delivery.dash as module

    original = module.ffprobe_path
    module.ffprobe_path = lambda ffmpeg: None  # type: ignore[assignment]
    try:
        with pytest.raises(DashError) as failure:
            await joined(joiner, link(server))
    finally:
        module.ffprobe_path = original
    assert "ffprobe was not found" in str(failure.value)
    assert requests_of(server, "cdn.example") == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("layout", "options"),
    [
        ("fmp4", {}),
        ("fmp4", {"iv": "stated"}),
        ("fmp4", {"init": True}),
        ("fmp4", {"inline": True}),
        ("ts", {}),
        ("ranges", {"iv": "stated"}),
    ],
)
async def test_aes_128_segments_are_decrypted_by_their_key(
    tmp_path: Path, layout: str, options: dict[str, object]
) -> None:
    plain = hls_audio(f"hls-{layout}", 6, layout)
    server = Server(encrypted(plain, **options))  # type: ignore[arg-type]
    result = await joined(Dash(tmp_path, FFMPEG), link(server))
    assert abs(result.seconds - 6.0) < 0.3
    keys = [r for r in requests_of(server, "cdn.example") if r.url.path.endswith("key.bin")]
    assert len(keys) == (0 if options.get("inline") else 1)  # (asked for once)


@pytest.mark.anyio
async def test_a_key_the_network_policy_refuses_ends_the_join(tmp_path: Path) -> None:
    folder = encrypted(hls_audio("hls-fmp4", 6, "fmp4"))
    server = Server(folder)
    server.edit["out.m3u8"] = lambda text: text.replace(
        'URI="key.bin"', 'URI="https://keys.example/key.bin"'
    )
    server.refused.add("keys.example")
    with pytest.raises(DashError) as failure:
        await joined(Dash(tmp_path, FFMPEG), link(server))
    assert failure.value.kind == "denied"


@pytest.mark.anyio
async def test_a_wrong_key_is_an_error(tmp_path: Path) -> None:
    folder = encrypted(hls_audio("hls-ts", 6, "ts"))
    server = Server(folder)
    server.edit["out.m3u8"] = lambda text: text.replace('URI="key.bin"', 'URI="wrong.bin"')
    with pytest.raises(DashError) as failure:
        await joined(Dash(tmp_path, FFMPEG), link(server))
    assert failure.value.kind == "error" and "its key does not decrypt" in str(failure.value)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("edit", "said"),
    [
        (
            lambda t: t.replace(
                "#EXTINF",
                '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://made-up",'
                'KEYFORMAT="com.apple.streamingkeydelivery",KEYFORMATVERSIONS="1"\n#EXTINF',
                1,
            ),
            "protected audio (SAMPLE-AES)",
        ),
        (
            lambda t: t.replace(
                "#EXTINF",
                '#EXT-X-KEY:METHOD=AES-128,URI="https://lic.example/k",'
                'KEYFORMAT="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"\n#EXTINF',
                1,
            ),
            "protected audio (AES-128)",
        ),
        (lambda t: t.replace("#EXT-X-ENDLIST", ""), "a live playlist"),
        (
            lambda t: t.replace("#EXT-X-ENDLIST", "").replace(
                "#EXT-X-PLAYLIST-TYPE:VOD", "#EXT-X-PLAYLIST-TYPE:EVENT"
            ),
            "a live playlist",
        ),
        (
            lambda t: t.replace(
                '#EXT-X-MAP:URI="init.mp4"',
                '#EXT-X-KEY:METHOD=AES-128,URI="key.bin"\n#EXT-X-MAP:URI="init.mp4"',
            ),
            "an encrypted initialization section without its IV",
        ),
    ],
)
async def test_drm_live_and_unreadable_playlists_are_refused_before_any_segment(
    tmp_path: Path, edit: object, said: str
) -> None:
    server = Server(hls_audio("hls-fmp4", 6, "fmp4"))
    server.edit["out.m3u8"] = edit
    with pytest.raises(DashError) as failure:
        await joined(Dash(tmp_path, FFMPEG), link(server))
    assert failure.value.kind == "unsupported" and said in str(failure.value)
    assert requests_of(server, "cdn.example") == []


@pytest.mark.anyio
async def test_a_broken_segment_is_asked_for_again_then_ends_the_join(tmp_path: Path) -> None:
    folder = hls_audio("hls-ts", 6, "ts")
    server = Server(folder)
    server.faults["seg_1.ts"] = [0]  # breaks once: asked again
    result = await joined(Dash(tmp_path, FFMPEG), link(server))
    assert abs(result.seconds - 6.0) < 0.3
    assert sum(r.url.path.endswith("seg_1.ts") for r in server.seen) == 2
    server = Server(folder)
    server.faults["seg_2.ts"] = [500, 500]
    with pytest.raises(DashError) as failure:
        await joined(Dash(tmp_path / "again", FFMPEG), link(server))
    assert failure.value.kind == "error" and "asked twice" in str(failure.value)
    server = Server(folder)
    server.faults["seg_0.ts"] = [404]
    with pytest.raises(DashError) as failure:
        await joined(Dash(tmp_path / "missing", FFMPEG), link(server))
    assert failure.value.kind == "failed"


@pytest.mark.anyio
async def test_a_slow_segment_times_out_and_leaves_nothing(tmp_path: Path) -> None:
    server = Server(hls_audio("hls-ts", 6, "ts"))
    server.delays["seg_2.ts"] = 30.0
    joiner = Dash(tmp_path, FFMPEG)
    began = time.monotonic()
    with pytest.raises(DashError) as failure:
        await joined(joiner, link(server), deadline=1.0)
    assert failure.value.kind == "timeout" and time.monotonic() - began < 5
    assert not joiner.joining("h" * 64)
    assert [p async for p in anyio.Path(tmp_path).iterdir()] == []


@pytest.mark.anyio
async def test_a_preview_is_refused_by_the_playlist_s_length(tmp_path: Path) -> None:
    server = Server(hls_audio("hls-fmp4", 6, "fmp4"))
    with pytest.raises(DashError) as failure:
        await joined(Dash(tmp_path, FFMPEG), link(server), seconds=30.0)
    assert failure.value.kind == "short" and requests_of(server, "cdn.example") == []


@pytest.mark.anyio
@pytest.mark.parametrize("during", ["segments", "remux"])
async def test_a_join_given_up_midway_stops_and_leaves_no_ffmpeg_and_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, during: str
) -> None:
    """The play that began the join gives it up (``let_go``, another add-on's audio came
    first) while its segments come, or while ffmpeg copies the audio out: the join, in the
    background, stops; no process is left running and the folder is empty."""
    started: list[anyio.abc.Process] = []
    remuxing = anyio.Event()
    real = anyio.open_process

    async def watched(*args: Any, **kwargs: Any) -> anyio.abc.Process:
        process = await real(*args, **kwargs)
        started.append(process)
        if len(started) == 2:  # (ffprobe, then the remux)
            remuxing.set()
        return process

    monkeypatch.setattr(dash_module.anyio, "open_process", watched)
    server = Server(hls_audio("hls-ts", 6, "ts"))
    ffmpeg = FFMPEG
    if during == "segments":
        server.delays["seg_2.ts"] = 30.0
    else:
        slow = tmp_path / "slow-ffmpeg"
        slow.write_text("#!/bin/sh\nexec sleep 30\n")
        slow.chmod(0o755)
        ffmpeg = str(slow)
    folder = tmp_path / "joins"
    key = "h" * 64
    began = time.monotonic()
    async with anyio.create_task_group() as background:
        joiner = Dash(folder, ffmpeg, spawn=background.start_soon)
        joiner.ffprobe = shutil.which("ffprobe") or "ffprobe"

        with anyio.move_on_after(0.5):  # the play's own time (the join goes on, for a retry)
            await joined(joiner, link(server), deadline=0.5, lasting=30.0)
        await (remuxing if during == "remux" else server.slowed).wait()
        job = joiner._jobs[key]  # (going on: nobody waits for it now)
        joiner.let_go(key)
        with anyio.fail_after(5):
            await job.done.wait()
        assert not joiner.joining(key) and job.error is not None
    assert time.monotonic() - began < 6
    assert len(started) == (0 if during == "segments" else 2)  # (ffprobe, then the remux)
    assert all(p.returncode is not None for p in started)
    assert [p async for p in anyio.Path(folder).iterdir()] == []


@pytest.mark.anyio
async def test_playlists_are_read_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While a playlist is read (here made slow), other requests go on: a direct play's
    work is not held up by it."""
    real = dash_module.hls.plan

    def slow(data: bytes, url: str) -> object:
        time.sleep(0.5)
        return real(data, url)

    monkeypatch.setattr(dash_module.hls, "plan", slow)
    server = Server(hls_audio("hls-ts", 6, "ts"))
    ticks = 0

    async def other_play() -> None:
        nonlocal ticks
        while True:
            await anyio.sleep(0.02)
            ticks += 1

    async with anyio.create_task_group() as group:
        group.start_soon(other_play)
        began = time.monotonic()
        await joined(Dash(tmp_path, FFMPEG), link(server))
        took = time.monotonic() - began
        group.cancel_scope.cancel()
    assert took >= 0.5 and ticks >= 0.5 * (0.5 / 0.02)  # (it went on throughout)

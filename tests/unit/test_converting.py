"""Streamed conversions (``delivery/converting.py``): the source read from its first bytes,
Navidrome 0.65.0's decision and command, its answer's headers, the MP3 Info frame and the
estimated length, the limit and the settings that keep a request download-first."""

from __future__ import annotations

import struct
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import anyio
import pytest

from shijhon.delivery import conversion_source
from shijhon.delivery.conversion_source import MORE, Source
from shijhon.delivery.converting import (
    DEFAULT_COMMANDS,
    Conversions,
    Plan,
    Wanted,
    content_length,
    converts,
    duration_of,
    go_float32,
    has_audio,
    headers,
    piped_head,
    plan,
)
from shijhon.delivery.length import PEEK_BYTES
from shijhon.proxy.params import RestCall


def _audio(path: Path, *args: str, seconds: int = 3, source: str = "") -> bytes:
    made = source or f"sine=frequency=440:duration={seconds}"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "lavfi", "-i", made, *args, str(path)],
        check=True,
    )
    return path.read_bytes()


def _source(data: bytes) -> Source | str:
    found = conversion_source.read(data[:PEEK_BYTES], len(data), len(data) <= PEEK_BYTES)
    assert found is not MORE
    return found  # type: ignore[return-value]


def test_flac_tells_its_rate_channels_length_and_audio_bitrate(tmp_path: Path) -> None:
    data = _audio(tmp_path / "a.flac", "-ar", "96000", "-ac", "2", "-c:a", "flac")
    source = _source(data)
    assert isinstance(source, Source)
    assert (source.container, source.lossless, source.rate, source.channels) == (
        "flac", True, 96000, 2,
    )  # fmt: skip
    assert source.seconds == 3.0 and source.kbps is not None
    # Padding is no audio (TagLib counts from the last metadata block on).
    padded = data[:4] + bytes([data[4] & 0x7F]) + data[5:8]
    rest = data[8 + int.from_bytes(data[5:8], "big") :]
    padding = bytes([0x81]) + (512 * 1024).to_bytes(3, "big") + bytes(512 * 1024)
    with_padding = padded + data[8 : 8 + int.from_bytes(data[5:8], "big")] + padding + rest
    if data[4] & 0x80:  # (STREAMINFO was its only block)
        found = _source(with_padding)
        assert isinstance(found, Source) and found.kbps == source.kbps


def test_mp3_tells_its_bitrate_rate_and_channels(tmp_path: Path) -> None:
    data = _audio(tmp_path / "a.mp3", "-ar", "32000", "-ac", "1", "-b:a", "96k")
    source = _source(data)
    assert isinstance(source, Source)
    assert (source.container, source.rate, source.channels) == ("mp3", 32000, 1)
    assert source.kbps is not None and 95 <= source.kbps <= 98  # (its Xing header)
    assert source.seconds is not None and abs(source.seconds - 3) < 0.1


def test_a_fast_start_m4a_tells_taglib_s_bitrate(tmp_path: Path) -> None:
    data = _audio(
        tmp_path / "a.m4a", "-ac", "2", "-c:a", "aac", "-b:a", "256k", "-movflags", "+faststart",
        seconds=10,
    )  # fmt: skip
    source = _source(data)
    assert isinstance(source, Source)
    assert (source.container, source.lossless, source.rate, source.channels) == (
        "m4a", False, 44100, 2,
    )  # fmt: skip
    assert source.kbps is not None and 100 < source.kbps <= 270


def test_an_alac_m4a_is_lossless_with_its_bitrate(tmp_path: Path) -> None:
    data = _audio(tmp_path / "a.m4a", "-c:a", "alac", "-movflags", "+faststart")
    source = _source(data)
    assert isinstance(source, Source) and source.lossless and source.rate == 44100
    assert source.kbps is not None and source.kbps > 0


def test_an_m4a_whose_index_follows_its_audio_is_not_streamed(tmp_path: Path) -> None:
    data = _audio(tmp_path / "a.m4a", "-c:a", "aac", "-b:a", "128k")
    assert _source(data) == "its index (moov) follows its audio"


def test_ogg_wav_and_fragmented_mp4_are_read_with_what_they_tell(tmp_path: Path) -> None:
    fragmented = _audio(tmp_path / "f.m4a", "-c:a", "aac", "-movflags", "+frag_keyframe+empty_moov")
    found = _source(fragmented)
    assert isinstance(found, Source) and found.kbps is None  # (copied into one piece: not known)
    opus = _source(_audio(tmp_path / "a.opus", "-c:a", "libopus", "-ac", "2"))
    assert isinstance(opus, Source)
    assert (opus.container, opus.rate, opus.channels, opus.kbps) == ("opus", 48000, 2, None)
    vorbis = _source(
        _audio(tmp_path / "a.ogg", "-c:a", "vorbis", "-strict", "-2", "-ac", "2", "-ar", "32000"),
    )
    assert isinstance(vorbis, Source) and (vorbis.container, vorbis.rate) == ("ogg", 32000)
    wav = _source(_audio(tmp_path / "a.wav", "-ac", "2"))
    assert isinstance(wav, Source)
    assert (wav.container, wav.lossless, wav.kbps, wav.seconds) == ("wav", True, 1411, 3.0)
    flac_in_ogg = _source(_audio(tmp_path / "a.oga", "-c:a", "flac"))
    assert isinstance(flac_in_ogg, Source) and flac_in_ogg.container == "flac"
    assert flac_in_ogg.kbps is None  # (copied into FLAC for the library: another size)
    assert isinstance(_source(_audio(tmp_path / "a.mka", "-c:a", "flac")), str)


def test_more_is_asked_for_until_the_first_bytes_tell(tmp_path: Path) -> None:
    data = _audio(tmp_path / "b.m4a", "-c:a", "aac", "-movflags", "+faststart")
    assert conversion_source.read(data[:100], len(data), False) is MORE
    assert conversion_source.read(data[:100], 100, True) != MORE


def test_navidrome_s_decision() -> None:
    mp3 = Source("mp3", False, 320, 44100, 2)
    flac = Source("flac", True, 900, 44100, 2)
    assert converts("mp3", 128, mp3, "opus")
    assert not converts("mp3", 320, mp3, "opus")
    assert not converts("mp3", 0, mp3, "opus")
    assert converts("opus", 0, mp3, "opus")
    assert converts("", 128, mp3, "opus")
    assert not converts("", 320, mp3, "opus")
    assert not converts("", 128, mp3, "")  # no downsampling format: served as it is
    assert converts("mp3", 0, flac, "opus")
    m4a = Source("m4a", False, 256, 44100, 2)
    assert converts("aac", 0, m4a, "opus")  # (its suffix is m4a: converted)
    vague = Source("opus", False, None, 48000, 2)  # (its bitrate: only the whole file's)
    for cap in (64, 73, 128):
        assert converts("", cap, vague, "opus") is None  # (Navidrome decides)
        assert converts("opus", cap, vague, "opus") is None
    assert converts("mp3", 64, vague, "opus") is True  # (another format: converted)


def test_navidrome_s_arguments() -> None:
    flac = Source("flac", True, 900, 96000, 6)
    found = plan(Wanted("mp3", 320, 192, False), flac)
    assert found is not None
    args = found.arguments
    assert args == [
        "ffmpeg", "-i", "pipe:0", "-map", "0:a:0", "-map_metadata", "0", "-map_metadata",
        "0:s:a:0", "-c:a", "libmp3lame", "-b:a", "320k", "-ar", "48000", "-ac", "2", "-v",
        "0", "-f", "mp3", "-",
    ]  # fmt: skip
    opus = plan(Wanted("opus", 0, 128, False), Source("flac", True, 900, 44100, 2))
    assert isinstance(opus, Plan)
    assert (opus.bitrate, opus.arguments[11:17]) == (
        128, ["-b:a", "128k", "-ar", "48000", "-ac", "2"],
    )  # fmt: skip
    assert opus.arguments[-2:] == ["opus", "-"]
    lossy = plan(Wanted("aac", 0, 256, False), Source("mp3", False, 160, 44100, 2))
    assert lossy is not None and lossy.bitrate == 160  # the source's own
    capped = plan(Wanted("mp3", 128, 192, False), Source("mp3", False, 320, 44100, 2))
    assert capped is not None and capped.bitrate == 128
    unknown = plan(Wanted("mp3", 128, 192, False), Source("m4a", False, 0, 44100, 2))
    assert unknown is not None and unknown.bitrate == 0 and "-b:a" not in unknown.arguments
    vague = Source("opus", False, None, 48000, 2)
    assert plan(Wanted("mp3", 0, 192, False), vague) is None  # (its own: not known)
    assert plan(Wanted("mp3", 64, 192, False), vague) is None  # (nor whether above 64)
    lossless = plan(Wanted("mp3", 0, 192, False), Source("flac", True, None, 44100, 2))
    assert lossless is not None and lossless.bitrate == 192  # (the format's default)
    aac = plan(Wanted("aac", 0, 256, False), flac)
    assert aac is not None and aac.arguments[-9:] == [
        "-ar", "96000", "-ac", "6", "-v", "0", "-f", "adts", "-",
    ]  # fmt: skip
    # A rate the encoder does not take: the next one it takes (Navidrome 0.65).
    odd = Source("flac", True, 900, 32728, 2)
    for fmt, rate in (("mp3", "44100"), ("aac", "44100"), ("opus", "48000")):
        found = plan(Wanted(fmt, 0, 192, False), odd)
        assert found is not None and found.arguments[found.arguments.index("-ar") + 1] == rate
    high = plan(Wanted("aac", 0, 256, False), Source("flac", True, 900, 50000, 2))
    assert high is not None and "64000" in high.arguments


def test_a_fresh_conversion_s_headers() -> None:
    assert go_float32(240.0) == "240"
    assert go_float32(240.04) == "240.04"
    assert go_float32(0.5) == "0.5"
    assert go_float32(duration_of(30000)) == "30"
    assert content_length(240.0, 192) == 5_760_000  # Navidrome's estimate
    assert content_length(0.0, 192) is None and content_length(240.0, 0) is None
    out = dict(headers("opus", 30.0, None))
    assert out == {
        b"x-content-type-options": b"nosniff",
        b"x-content-duration": b"30",
        b"accept-ranges": b"none",
        b"content-type": b"audio/ogg",
    }
    assert dict(headers("mp3", 30.0, 123))[b"content-length"] == b"123"


# Navidrome's own cases (``core/ffmpeg/mp3_xing_test.go``), on frames made here.
STEREO = bytes([0xFF, 0xFB, 0x90, 0x00])  # MPEG 1, 128 kbit/s, 44100 Hz, stereo: 417 bytes
MONO = bytes([0xFF, 0xFB, 0x90, 0xC0])


def _frames(header: bytes, count: int = 3, size: int = 417) -> bytes:
    return (header + bytes(size - 4)) * count


def _id3(size: int) -> bytes:
    syncsafe = bytes((size >> shift) & 0x7F for shift in (21, 14, 7, 0))
    return b"ID3\x04\x00\x00" + syncsafe + bytes(size)


def _info(data: bytes | int, at: int, tag_at: int) -> tuple[bytes, int, int]:
    assert isinstance(data, bytes)
    tag = data[at + tag_at : at + tag_at + 4]
    flags, frames = struct.unpack(">II", data[at + tag_at + 4 : at + tag_at + 12])
    return tag, flags, frames


def test_an_mp3_conversion_gets_an_info_frame_stating_its_length() -> None:
    tag = _id3(500)
    audio = _frames(STEREO)
    out = piped_head(tag + audio, 1.0)
    assert isinstance(out, bytes)
    assert _info(out, len(tag), 36) == (b"Info", 1, 38)  # 1 s at 44100 Hz: 38 frames
    assert out[: len(tag)] == tag and out[len(tag) + 417 :] == audio
    assert out[len(tag) : len(tag) + 4] == bytes([0xFF, 0xFB, 0x90, 0x00])
    assert _info(piped_head(audio, 0.99), 0, 36)[2] == 38  # (rounded)
    rate_48k = bytes([0xFF, 0xFB, 0x94, 0x00])
    assert _info(piped_head(_frames(rate_48k, size=384), 1.0), 0, 36)[2] == 42
    assert _info(piped_head(_frames(MONO), 1.0), 0, 21) == (b"Info", 1, 38)
    # A first frame too small for the tag (MPEG 2, 8 kbit/s): the Info frame's bitrate is
    # raised to the first that fits it (16 kbit/s, 52 bytes).
    small = bytes([0xFF, 0xF3, 0x10, 0x00]) + bytes(22)
    raised = piped_head(small, 1.0)
    assert isinstance(raised, bytes) and raised[2] >> 4 == 2 and raised[52:] == small
    assert _info(raised, 0, 21) == (b"Info", 1, 38)
    # A CRC after the header: the Info frame has none.
    crc = piped_head(_frames(bytes([0xFF, 0xFA, 0x90, 0x00])), 1.0)
    assert isinstance(crc, bytes) and crc[1] == 0xFB and crc[36:40] == b"Info"


def test_what_the_info_frame_leaves_as_it_is() -> None:
    once = piped_head(_frames(STEREO), 1.0)
    assert isinstance(once, bytes) and piped_head(once, 99.0) == once  # (stated already)
    assert piped_head(_frames(STEREO), 0.0) == _frames(STEREO)  # (no length known)
    for header in (bytes([0xFF, 0xFB, 0xF0, 0x00]), bytes([0xFF, 0xFB, 0x9C, 0x00])):
        assert piped_head(_frames(header), 1.0) == _frames(header)  # (reserved values)
    opus = b"OggS" + bytes(500)
    assert piped_head(opus, 1.0) == opus
    adts = bytes([0xFF, 0xF1, 0x50, 0x80]) + bytes(500)
    assert piped_head(adts, 1.0) == adts
    huge = _id3(70_000) + _frames(STEREO)
    assert piped_head(huge, 1.0) == huge
    # More bytes asked for until they tell: the tag's header, the frame's, the frame.
    assert piped_head(b"ID3", 1.0) == 10
    assert piped_head(_id3(500)[:10], 1.0) == 514
    assert piped_head(_id3(500) + STEREO, 1.0) == 510 + 417


class _Navidrome:
    def __init__(self, transcodings: list[dict[str, Any]], players: list[dict[str, Any]]):
        self.rows, self.player_rows, self.reads = transcodings, players, 0

    async def transcodings(self) -> list[dict[str, Any]]:
        self.reads += 1
        return self.rows

    async def players(self) -> list[dict[str, Any]]:
        return self.player_rows


def _call(method: str = "GET", **params: str) -> RestCall:
    query = urlencode([("c", "app"), *params.items()]).encode()
    return RestCall.build("stream", method, b"/rest/stream", query, [], None)


def _wanted(conversions: Conversions, call: RestCall, requested: tuple[str, int]) -> Any:
    return anyio.run(conversions.wanted, call, "ann", requested, "opus")


def test_what_a_request_asks_and_what_keeps_it_download_first() -> None:
    navidrome = _Navidrome(
        [{"targetFormat": "mp3", "command": DEFAULT_COMMANDS["mp3"], "defaultBitRate": 160}],
        [{"userName": "ann", "client": "other", "maxBitRate": 96}],
    )
    conversions = Conversions(navidrome, limit=2, ffmpeg="ffmpeg")
    assert _wanted(conversions, _call(format="mp3"), ("mp3", 0)) == Wanted("mp3", 0, 160, False)
    assert _wanted(conversions, _call(maxBitRate="96"), ("", 96)) == Wanted("opus", 96, 128, False)
    estimate = _call(format="aac", estimateContentLength="true")
    assert _wanted(conversions, estimate, ("aac", 0)) == Wanted("aac", 0, 256, True)
    assert _wanted(conversions, _call(format="flac"), ("flac", 0)) == "flac output"
    assert _wanted(conversions, _call(format="mp3", timeOffset="10"), ("mp3", 0)) == "an offset"
    head = _call("HEAD")
    assert _wanted(conversions, head, ("mp3", 0)) == "a probe"
    assert navidrome.reads == 1  # (remembered)
    # A player of this user's app with its own settings, a customized command.
    navidrome.player_rows.append({"userName": "ann", "client": "app", "transcodingId": "x"})
    navidrome.rows[0]["command"] = "ffmpeg -i %s -f mp3 -"
    conversions._settings = None
    assert "customized" in _wanted(conversions, _call(format="mp3"), ("mp3", 0))
    assert "player" in _wanted(conversions, _call(format="opus"), ("opus", 0))


def test_output_with_audio_is_told_from_headers_alone(tmp_path: Path) -> None:
    silence = "anullsrc=r=48000:cl=stereo"
    short_opus = _audio(tmp_path / "s.opus", "-t", "2", "-c:a", "libopus", source=silence)
    assert len(short_opus) < 2048 and has_audio("opus", short_opus)
    short_aac = _audio(tmp_path / "s.aac", "-t", "1", "-c:a", "aac", "-f", "adts", source=silence)
    assert has_audio("aac", short_aac)
    mp3 = _audio(tmp_path / "s.mp3", "-t", "1", "-metadata", "title=T", source=silence)
    assert has_audio("mp3", mp3)
    header_only = mp3[: 10 + int.from_bytes(mp3[6:10], "big")]
    third = short_opus.index(b"OggS", short_opus.index(b"OggS", 4) + 4)
    assert not has_audio("mp3", header_only) and not has_audio("opus", short_opus[:third])


def test_the_settings_wait_includes_the_wait_for_a_refresh() -> None:
    import time as clock

    class Slow:
        async def transcodings(self) -> list[dict[str, Any]]:
            await anyio.sleep(10)
            return []

        async def players(self) -> list[dict[str, Any]]:
            return []

    import shijhon.delivery.converting as module

    saved = module.SETTINGS_WAIT
    module.SETTINGS_WAIT = 0.05
    try:
        conversions = Conversions(Slow(), limit=2, ffmpeg="ffmpeg")
        waits: list[float] = []

        async def one() -> None:
            began = clock.monotonic()
            assert await conversions._navidrome_settings() is None
            waits.append(clock.monotonic() - began)

        async def four() -> None:
            async with anyio.create_task_group() as tg:
                for _ in range(4):
                    tg.start_soon(one)

        anyio.run(four)
        assert max(waits) < 0.2
    finally:
        module.SETTINGS_WAIT = saved


def test_conversions_at_once_are_limited() -> None:
    conversions = Conversions(None, limit=2, ffmpeg="ffmpeg")
    first, second = conversions.reserve(), conversions.reserve()
    assert first is not None and second is not None and conversions.reserve() is None
    first()
    first()  # (given back once)
    assert conversions.running == 1 and conversions.reserve() is not None
    conversions.limit = 0
    assert not conversions.enabled and conversions.reserve() is None
    off = Conversions(None, limit=2, ffmpeg="ffmpeg")
    off.limit = 0
    assert _wanted(off, _call(format="mp3"), ("mp3", 0)) == "streamed conversions are off"


@pytest.mark.parametrize("value", ["1", "true", "True", "t"])
def test_estimate_content_length_as_navidrome_reads_it(value: str) -> None:
    from shijhon.delivery.converting import estimated

    assert estimated(_call(estimateContentLength=value))
    assert not estimated(_call(estimateContentLength="yes"))


def _run(
    conversions: Conversions,
    args: list[str],
    chunks: list[bytes],
    *,
    fails: Exception | None = None,
    size: int | None = None,
    duration: float = 0.0,
    length: int | None = None,
) -> tuple[Any, dict[str, Any]]:
    """A Run over ``chunks`` (then ``fails``), with what it did recorded."""
    from shijhon.delivery.converting import Plan as RunPlan

    seen: dict[str, Any] = {"closed": 0, "released": 0, "fallback": 0, "sent": []}

    async def body() -> Any:
        for chunk in chunks:
            yield chunk
        if fails is not None:
            raise fails

    async def close() -> None:
        seen["closed"] += 1

    def release() -> None:
        seen["released"] += 1

    async def fallback(receive: Any, send: Any) -> None:
        seen["fallback"] += 1

    source = Source("mp3", False, 128, 44100, 2)
    run = conversions.run(
        RunPlan(args, "mp3", 128, source), [(b"content-type", b"audio/mpeg")],
        lambda: (body(), close), close, size, release, fallback=fallback,
        background=lambda work: None, duration=duration, length=length,
    )  # fmt: skip
    return run, seen


async def _answer(run: Any, seen: dict[str, Any]) -> None:
    gone = anyio.Event()

    async def receive() -> dict[str, Any]:
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        seen["sent"].append(message)

    await run(receive, send)


def _mp3(tmp_path: Path, seconds: int = 4) -> bytes:
    return _audio(tmp_path / "in.mp3", "-b:a", "128k", seconds=seconds)


ARGS = ["ffmpeg", "-i", "pipe:0", "-c:a", "libmp3lame", "-b:a", "64k", "-v", "0", "-f", "mp3", "-"]


def test_a_conversion_never_called_gives_its_place_and_answer_back() -> None:
    import gc

    conversions = Conversions(None, limit=1, ffmpeg="ffmpeg")
    release = conversions.reserve()
    assert release is not None
    scheduled: list[Any] = []
    run = conversions.run(
        Plan(ARGS, "mp3", 64, Source("mp3", False, 128, 44100, 2)), [], lambda: (None, _noop),
        _noop, None, release, background=scheduled.append,
    )  # fmt: skip
    del run
    gc.collect()
    assert conversions.running == 0 and scheduled == [_noop]


async def _noop() -> None:
    return None


def test_a_discarded_conversion_answers_by_its_fallback() -> None:
    conversions = Conversions(None, limit=1, ffmpeg="ffmpeg")
    release = conversions.reserve()
    assert release is not None
    run, seen = _run(conversions, ARGS, [b""])
    run._release = release  # (its place)

    async def both() -> None:
        await run.discard()
        await _answer(run, seen)

    anyio.run(both)
    assert seen["fallback"] == 1 and conversions.running == 0


def test_ffmpeg_that_does_not_start_answers_by_the_fallback(tmp_path: Path) -> None:
    conversions = Conversions(None, limit=1, ffmpeg="ffmpeg")
    run, seen = _run(conversions, ["/nonexistent/ffmpeg", "-"], [_mp3(tmp_path)])
    anyio.run(_answer, run, seen)
    assert seen["fallback"] == 1 and seen["closed"] == 1 and seen["released"] == 1
    assert seen["sent"] == []


def test_a_conversion_with_no_audio_answers_by_the_fallback() -> None:
    conversions = Conversions(None, limit=1, ffmpeg="ffmpeg")
    run, seen = _run(conversions, ["true"], [b"x" * 1000])
    anyio.run(_answer, run, seen)
    assert seen["fallback"] == 1 and seen["sent"] == [] and seen["closed"] == 1


@pytest.mark.parametrize("size", [None, 10**9])
def test_a_source_that_breaks_off_never_ends_cleanly(tmp_path: Path, size: int | None) -> None:
    """Of a size not told, or one told: an error from the source after its first part,
    with ffmpeg ending well on what it got - the answer has no clean end."""
    data = _mp3(tmp_path, seconds=6)
    conversions = Conversions(None, limit=1, ffmpeg="ffmpeg")
    chunks = [data[i : i + 16384] for i in range(0, 65536, 16384)]
    run, seen = _run(conversions, ARGS, chunks, fails=OSError("reset"), size=size)
    anyio.run(_answer, run, seen)
    starts = [m for m in seen["sent"] if m["type"] == "http.response.start"]
    ends = [m for m in seen["sent"] if m["type"] == "http.response.body" and not m["more_body"]]
    assert len(starts) == 1 and ends == []
    assert seen["closed"] == 1 and seen["released"] == 1


def test_a_whole_source_ends_cleanly(tmp_path: Path) -> None:
    data = _mp3(tmp_path)
    conversions = Conversions(None, limit=1, ffmpeg="ffmpeg")
    run, seen = _run(conversions, ARGS, [data], size=len(data))
    anyio.run(_answer, run, seen)
    ends = [m for m in seen["sent"] if m["type"] == "http.response.body" and not m["more_body"]]
    assert len(ends) == 1 and not conversions.processes


def _body(seen: dict[str, Any]) -> bytes:
    return b"".join(m["body"] for m in seen["sent"] if m["type"] == "http.response.body")


def test_the_output_has_navidromes_info_frame(tmp_path: Path) -> None:
    data = _mp3(tmp_path)
    conversions = Conversions(None, limit=1, ffmpeg="ffmpeg")
    run, seen = _run(conversions, ARGS, [data], size=len(data), duration=4.0)
    anyio.run(_answer, run, seen)
    body = _body(seen)
    found = piped_head(body, 4.0)
    assert body.find(b"Info") > 0 and found == body  # (once, and stated already)


@pytest.mark.parametrize("length", [5000, 200_000])
def test_an_estimated_length_is_the_body_s_length(tmp_path: Path, length: int) -> None:
    """Cut at the estimate when the conversion goes past it, padded with zeros when it
    ends short of it, as Navidrome sends it (``DevMatchEstimatedContentLength``)."""
    data = _mp3(tmp_path)
    conversions = Conversions(None, limit=1, ffmpeg="ffmpeg")
    run, seen = _run(conversions, ARGS, [data], size=len(data), length=length)
    anyio.run(_answer, run, seen)
    body = _body(seen)
    ends = [m for m in seen["sent"] if m["type"] == "http.response.body" and not m["more_body"]]
    assert len(body) == length and len(ends) == 1
    if length > 100_000:  # (4 s at 64 kbit/s is about 32 KB)
        assert body.rstrip(b"\0") != body and len(body.rstrip(b"\0")) < 40_000
    assert seen["released"] == 1 and not conversions.processes

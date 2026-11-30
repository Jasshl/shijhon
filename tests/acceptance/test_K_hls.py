"""Suite K (continued) — HLS links joined into one file.

An add-on's link to an HLS playlist (made-up audio: ffmpeg's hls muxer over a synthetic
tone, the segments and keys on another origin than the playlist) plays as one ordinary
file, as a joined DASH song does: a native FLAC or a fast-start M4A, the audio copied, not
converted, with ranges, HEAD and a strong ETag; it is kept in the library and placed there
by download-first. A link is known by its answer's ``manifest``, its ``.m3u8`` path, its
content type, or its first bytes. AES-128 segments are decrypted with a key asked for
through the add-on's client; DRM, live playlists and hosts the network policy denies fall
through to the next add-on without a segment fetched.
"""

from __future__ import annotations

import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from mutagen.flac import FLAC
from mutagen.mp4 import MP4
from mutagen.oggopus import OggOpus

from shijhon.delivery.dash import Dash
from tests.conftest import NavidromeFactory
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.fake_addon import FakeAddon, FakeTrack
from tests.harness.hls_fixtures import encrypted, hls_audio
from tests.harness.library import frequency_for, tone

SECONDS = 6  # three segments of two seconds (and a last short one)


@pytest.fixture(scope="module")
def world(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[DeliveryWorld]:
    with delivery_world(
        navidrome_factory(),
        tmp_path_factory.mktemp("hls"),
        length_tolerance_seconds=1.0,
        budget_seconds=4.0,
        keep_streamed_audio=True,
    ) as w:
        yield w


@pytest.fixture
def a_and_b(world: DeliveryWorld) -> Iterator[tuple[FakeAddon, FakeAddon]]:
    """A (whose links are HLS) before B (a direct FLAC), as the only sources."""
    world.clear_sources()
    a, b = world.addon("A"), world.addon("B")
    world.add_source(a)
    world.add_source(b)
    yield a, b
    world.clear_sources()


@pytest.fixture
def only_a(world: DeliveryWorld) -> Iterator[FakeAddon]:
    """A, an add-on whose links are all HLS, as the only source."""
    world.clear_sources()
    a = world.addon("A")
    world.add_source(a)
    yield a
    world.clear_sources()


@pytest.fixture
def dash(world: DeliveryWorld) -> Iterator[Dash]:
    joiner = world.services.deliverer.dash
    assert joiner is not None
    yield joiner
    settings = world.services.deliverer.settings
    settings.dash_quality_from, settings.dash_quality_to = "any", "lossless"


def hls_song(
    world: DeliveryWorld,
    key: str,
    a: FakeAddon,
    b: FakeAddon | None = None,
    *,
    layout: str = "fmp4",
    folder: Path | None = None,
    **hls: Any,
) -> tuple[str, FakeTrack, Path]:
    """A one-track catalog song: A's link to it is HLS, B's (when given) a direct FLAC.
    Returns (song ID, A's track, the tone it is made of)."""
    addons = [b] if b is not None else []
    song, fakes, _ = world.placeholder_track(key, addons, seconds=SECONDS)
    isrc = next(iter(fakes.values())).isrc if fakes else _isrc(world, song)
    folder = folder or hls_audio(key, SECONDS, layout)
    fake = a.add(FakeTrack(isrc=isrc, audio=folder / "out.m3u8", hls=folder, **hls))
    return song, fake, tone(frequency_for(key), SECONDS, "flac")


def _isrc(world: DeliveryWorld, song: str) -> str:
    row = world.server.call(
        lambda: world.services.store.fetchone(
            "SELECT isrc FROM placeholders WHERE song_id = ?", [song]
        )
    )
    assert row is not None
    return str(row["isrc"])


def stream(
    world: DeliveryWorld, song: str, headers: dict[str, str] | None = None, **params: object
) -> httpx.Response:
    return world.client().request("stream", {"id": song, **params}, headers=headers)


def pcm(data: bytes) -> bytes:
    """Decoded audio (16-bit stereo samples at 44.1 kHz)."""
    return subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", "pipe:0", "-f", "s16le", "-ac", "2",
         "-ar", "44100", "pipe:1"],
        input=data, capture_output=True, check=True,
    ).stdout  # fmt: skip


def state(world: DeliveryWorld, song: str) -> dict[str, object]:
    found = world.server.call(
        lambda: world.services.store.fetchone(
            "SELECT state, path FROM placeholders WHERE song_id = ?", [song]
        )
    )
    assert found is not None
    return dict(found)


def kept(world: DeliveryWorld, song: str, timeout: float = 20.0) -> Path:
    """Until the song's audio is in the library: its file."""
    deadline = time.monotonic() + timeout
    while (found := state(world, song))["state"] != "delivered":
        assert time.monotonic() < deadline, "the joined audio was not kept"
        time.sleep(0.1)
    return world.services.engine.layout.absolute(str(found["path"]))


def a_source(world: DeliveryWorld) -> Any:
    return next(s for s in world.server.call(world.services.sources.enabled) if s.name == "A")


def test_a_song_from_an_hls_only_add_on_plays_seeks_and_is_kept(
    world: DeliveryWorld, only_a: FakeAddon, dash: Dash, tmp_path: Path
) -> None:
    a = only_a
    song, _, source = hls_song(world, "h-basic", a, layout="flac")
    whole = stream(world, song)
    assert whole.status_code == 200 and whole.headers["content-type"] == "audio/flac"
    assert whole.headers["accept-ranges"] == "bytes"
    assert whole.headers["content-length"] == str(len(whole.content))
    etag = whole.headers["etag"]
    assert etag.startswith('"') and not etag.startswith("W/")
    path = tmp_path / "whole.flac"
    path.write_bytes(whole.content)
    flac = FLAC(path)
    assert flac.info.total_samples > 0 and abs(flac.info.length - SECONDS) < 0.1
    assert pcm(whole.content)[: 44100 * 4] == pcm(source.read_bytes())[: 44100 * 4]
    data = whole.content
    for header, expected in (("bytes=1000-", data[1000:]), ("bytes=-64", data[-64:])):
        # A seek: the same bytes, from the joined file or - once it is kept - from
        # Navidrome's copy of it (the very file the play was sent).
        part = stream(world, song, {"range": header})
        assert part.status_code == 206 and part.content == expected, header
        assert part.headers.get("etag", etag) == etag
    # The playlist from the add-on's origin once, each segment once from the other origin.
    assert [r["origin"] for r in a.requests("m3u8")] == ["main"]
    names = [r["name"] for r in a.requests("segment")]
    assert sorted(names) == sorted({*names}) and "init.mp4" in names
    # Kept in the library, as a joined DASH song is: the same song ID, its length read.
    assert kept(world, song).suffix == ".flac"
    info = world.client().ok("getSong", {"id": song})["song"]
    assert info["suffix"] == "flac" and info["duration"] == SECONDS
    a.clear()
    again = stream(world, song)  # Navidrome's own file from now on
    assert again.status_code == 200 and a.requests() == []


@pytest.mark.parametrize("said_by", ["field", "path", "type", "sniff"])
def test_an_hls_link_is_known_by_its_answer_its_path_its_type_or_its_first_bytes(
    world: DeliveryWorld, a_and_b: tuple[FakeAddon, FakeAddon], dash: Dash, said_by: str
) -> None:
    a, b = a_and_b
    song, _, _ = hls_song(world, f"h-said-{said_by}", a, b, layout="ts", hls_link=said_by)
    whole = stream(world, song)
    assert whole.status_code == 200 and whole.headers["content-type"] == "audio/mp4"
    assert b.requests("audio") == [] and a.requests("segment")
    data = whole.content
    assert data.find(b"moov") < data.find(b"mdat") and b"moof" not in data  # fast start


@pytest.mark.parametrize("layout", ["fmp4", "ranges", "packed", "mp3"])
def test_aes_128_and_every_ordinary_layout_play(
    world: DeliveryWorld, a_and_b: tuple[FakeAddon, FakeAddon], dash: Dash, layout: str
) -> None:
    a, b = a_and_b
    plain = hls_audio(f"h-layout-{layout}", SECONDS, layout)
    folder = encrypted(plain, iv="stated" if layout == "ranges" else "sequence")
    song, _, _ = hls_song(world, f"h-layout-{layout}", a, b, folder=folder)
    whole = stream(world, song)
    assert whole.status_code == 200 and b.requests("audio") == []
    wanted = "audio/mpeg" if layout == "mp3" else "audio/mp4"
    assert whole.headers["content-type"] == wanted
    keys = [r for r in a.requests("segment") if r["name"] == "key.bin"]
    assert len(keys) == 1 and keys[0]["origin"] == "cdn"


def test_a_master_playlist_s_best_variant_within_the_range_plays(
    world: DeliveryWorld, a_and_b: tuple[FakeAddon, FakeAddon], dash: Dash
) -> None:
    a, _ = a_and_b
    settings = world.services.deliverer.settings
    settings.dash_quality_from, settings.dash_quality_to = "192", "320"
    song, _, _ = hls_song(world, "h-master", a, layout="master")
    whole = stream(world, song)
    assert whole.status_code == 200 and whole.headers["content-type"] == "audio/mp4"
    assert [r["name"] for r in a.requests("m3u8")] == ["out.m3u8", "v_1.m3u8"]
    assert {r["name"] for r in a.requests("segment")} >= {"init_1.mp4", "s_1_0.m4s"}


REFUSED = {
    "fairplay": lambda name, text: text.replace(
        "#EXTINF",
        '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://made-up",'
        'KEYFORMAT="com.apple.streamingkeydelivery",KEYFORMATVERSIONS="1"\n#EXTINF',
        1,
    ),
    "live": lambda name, text: text.replace("#EXT-X-ENDLIST", ""),
    "parts": lambda name, text: text.replace(
        "#EXTINF:1.996916", "#EXT-X-DISCONTINUITY\n#EXTINF:1.996916", 1
    ),
}


@pytest.mark.parametrize("case", sorted(REFUSED))
def test_drm_live_and_parted_playlists_fall_through_without_a_segment(
    world: DeliveryWorld, a_and_b: tuple[FakeAddon, FakeAddon], dash: Dash, case: str
) -> None:
    a, b = a_and_b
    song, _, _ = hls_song(world, f"h-refused-{case}", a, b, hls_edit=REFUSED[case])
    whole = stream(world, song)
    assert whole.status_code == 200 and b.requests("audio")
    assert a.requests("m3u8") and a.requests("segment") == []
    source = a_source(world)
    assert source.stats.errors_since_success == 0  # (not the add-on's error: no cooldown)
    assert "unsupported HLS" in (source.stats.last_failure or "")


def test_a_segment_host_the_network_policy_denies_is_never_asked(
    world: DeliveryWorld, a_and_b: tuple[FakeAddon, FakeAddon], dash: Dash
) -> None:
    a, b = a_and_b

    def private(name: str, text: str) -> str:
        return text.replace("http://cdn.fake.test", "http://private.fake.test")

    song, _, _ = hls_song(world, "h-private", a, b, hls_edit=private)
    assert stream(world, song).status_code == 200 and b.requests("audio")
    assert a.requests("m3u8") and a.requests("segment") == []


def test_a_segment_that_fails_twice_falls_through_and_once_is_asked_again(
    world: DeliveryWorld, a_and_b: tuple[FakeAddon, FakeAddon], dash: Dash
) -> None:
    a, b = a_and_b
    song, _, _ = hls_song(world, "h-retry", a, b, segment_faults={"seg_1.m4s": [503]})
    assert stream(world, song).status_code == 200 and b.requests("audio") == []
    assert [r["name"] for r in a.requests("segment")].count("seg_1.m4s") == 2
    song, _, _ = hls_song(world, "h-broken", a, b, segment_faults={"seg_1.m4s": [500, 500]})
    assert stream(world, song).status_code == 200 and b.requests("audio")


@pytest.mark.parametrize("said_by", ["field", "sniff"])
def test_download_first_places_an_hls_song_in_the_library(
    world: DeliveryWorld,
    a_and_b: tuple[FakeAddon, FakeAddon],
    dash: Dash,
    tmp_path: Path,
    said_by: str,
) -> None:
    """(A fetch for the library asks for the add-on's file as it is, not in final form: a
    link known by its first bytes alone is told on that path too.)"""
    a, b = a_and_b
    song, _, _ = hls_song(world, f"h-download-{said_by}", a, b, layout="ts", hls_link=said_by)
    conversions = world.services.interceptor.conversions
    assert conversions is not None
    conversions.limit = 0  # (download-first: test_an_hls_song_is_converted_as_it_streams)
    try:
        response = stream(world, song, maxBitRate=96, format="mp3")
    finally:
        conversions.limit = 4
    assert response.status_code == 200 and response.headers["content-type"] == "audio/mpeg"
    info = world.client().ok("getSong", {"id": song})["song"]
    assert info["suffix"] == "m4a" and info["duration"] == SECONDS
    assert b.requests("audio") == []
    a.clear()
    raw = stream(world, song)
    assert a.requests() == [] and raw.headers["content-type"] == "audio/mp4"
    path = tmp_path / "library.m4a"
    path.write_bytes(raw.content)
    assert abs(MP4(path).info.length - SECONDS) < 0.2


@pytest.mark.parametrize("layout", ["ts", "fmp4"])
def test_an_hls_song_is_converted_as_it_streams(
    world: DeliveryWorld, only_a: FakeAddon, dash: Dash, layout: str
) -> None:
    """The joined file of an HLS song (an M4A with its index first) is converted as it is
    sent - the song being kept as the joined file, as a plain play's would be - nothing
    downloaded first."""
    song, _, _ = hls_song(world, f"h-converted-{layout}", only_a, layout=layout)
    conversions = world.services.interceptor.conversions
    assert conversions is not None
    started = conversions.started
    fetches = world.services.download_first.fetches
    response = stream(world, song, maxBitRate=96, format="mp3")
    assert response.status_code == 200 and response.headers["content-type"] == "audio/mpeg"
    assert response.headers["accept-ranges"] == "none" and "etag" not in response.headers
    assert conversions.started == started + 1
    assert world.services.download_first.fetches == fetches
    decoded = pcm(response.content)
    assert abs(len(decoded) / (44100 * 4) - SECONDS) < 0.3
    assert kept(world, song).suffix == ".m4a"  # (Keep streamed songs is on here)


def test_an_opus_song_is_in_final_form_and_kept_exactly(
    world: DeliveryWorld, only_a: FakeAddon, dash: Dash, tmp_path: Path
) -> None:
    """An HLS song of Opus: the joined Ogg Opus carries its placeholder's tags and
    Shijhon's own ETag; a range goes on in that file, the library gets exactly its bytes,
    and an app that names its ETag after the keep is answered from the library."""
    song, _, _ = hls_song(world, "h-opus-final", only_a, layout="opus")
    whole = stream(world, song)
    assert whole.status_code == 200 and whole.headers["content-type"] == "audio/ogg"
    etag = whole.headers["etag"]
    assert etag.startswith('"sf-')
    path = tmp_path / "whole.opus"
    path.write_bytes(whole.content)
    title = world.client().ok("getSong", {"id": song})["song"]["title"]
    assert OggOpus(path)["title"] == [title]
    part = stream(world, song, {"range": "bytes=1000-1999"})
    assert part.status_code == 206 and part.content == whole.content[1000:2000]
    assert kept(world, song).read_bytes() == whole.content
    later = stream(world, song, {"range": "bytes=2000-2999"})
    assert later.status_code == 206 and later.content == whole.content[2000:3000]
    named = stream(world, song, {"range": "bytes=0-", "if-none-match": etag})
    assert named.status_code == 206 and named.content == whole.content


@pytest.mark.parametrize("first", ["head", "bytes=0-1", "bytes=200-", "bytes=60000-"])
def test_a_cold_head_short_range_or_seek_of_a_generic_link_is_the_song_s(
    world: DeliveryWorld, only_a: FakeAddon, dash: Dash, first: str
) -> None:
    """A link of a generic content type whose origin answers ranges, and the song's first
    request is a HEAD, a short range, a seek within the playlist's size or past its end:
    the answer is the joined song's (its placeholder's tags in it), as the whole file
    asked for afterwards shows."""
    key = f"h-cold-{first.replace('=', '-')}"
    song, _, _ = hls_song(world, key, only_a, layout="ts", hls_link="sniff")
    if first == "head":
        answer = world.client().request("stream", {"id": song}, http_method="HEAD")
    else:
        answer = stream(world, song, {"range": first})
    whole = stream(world, song)
    assert whole.status_code == 200 and whole.headers["content-type"] == "audio/mp4"
    assert whole.content[4:8] == b"ftyp"
    if first == "head":
        assert answer.status_code == 200
        assert answer.headers["content-length"] == str(len(whole.content))
        assert answer.headers["content-type"] == "audio/mp4"
    else:
        start, _, end = first[6:].partition("-")
        wanted = whole.content[int(start) : int(end) + 1 if end else None]
        assert answer.status_code == 206 and answer.content == wanted
    # The request (and final form's read of the first part, which tells it), the join's.
    asked = only_a.requests("m3u8")
    assert len(asked) <= 3

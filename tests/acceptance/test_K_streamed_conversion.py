"""Suite K (continued) - streamed conversions (``delivery/converting.py``).

A ``stream`` from the start that Navidrome would convert into MP3, Opus or AAC is converted
as the add-on's answer arrives, and answered as Navidrome answers a fresh conversion. The
format pairs of the measurement study (FLAC to MP3 and to Opus, MP3 to a lower MP3, M4A to
MP3) are checked against the test Navidrome's own conversion of the same file; what cannot
be streamed so goes download-first, as before; a client that leaves stops ffmpeg and the
add-on's answer; the song is kept by ``keep_streamed_audio`` only, as a plain play's is,
and the file kept is the final form; the hour's allowance is not touched; the first byte
comes long before download-first's.
"""

from __future__ import annotations

import io
import socket
import statistics
import subprocess
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import anyio
import httpx
import pytest
from mutagen.mp3 import MP3

from tests.conftest import NavidromeFactory
from tests.harness.dash_fixtures import dash_audio
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.fake_addon import FakeAddon, FakeTrack

SECONDS = 20
NAVIDROME_HEADERS = (
    b"content-type",
    b"accept-ranges",
    b"x-content-duration",
    b"x-content-type-options",
)


@pytest.fixture(scope="module")
def world(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[DeliveryWorld]:
    with delivery_world(navidrome_factory(), tmp_path_factory.mktemp("streamed")) as w:
        yield w


@pytest.fixture
def addon(world: DeliveryWorld) -> Iterator[FakeAddon]:
    world.clear_sources()
    source = world.addon("Source")
    world.add_source(source)
    yield source
    world.clear_sources()
    retention = world.services.deliverer.retention
    assert retention is not None
    retention.enabled = False
    conversions = world.services.interceptor.conversions
    assert conversions is not None
    conversions.limit = 4


def noise(path: Path, *codec: str, seconds: int = SECONDS) -> Path:
    """Invented audio that does not compress to nothing: pink noise and two tones."""
    subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-y",
         "-f", "lavfi", "-i", f"anoisesrc=color=pink:amplitude=0.15:duration={seconds}:seed=7",
         "-f", "lavfi", "-i", f"sine=frequency=331:duration={seconds}",
         "-filter_complex", "[0][1]amix=inputs=2:normalize=0,aformat=sample_rates=44100:"
         "channel_layouts=stereo", *codec, str(path)],
        check=True,
    )  # fmt: skip
    return path


FORMATS: dict[str, tuple[str, list[str]]] = {
    "flac": ("audio/flac", ["-c:a", "flac", "-sample_fmt", "s16"]),
    "mp3": ("audio/mpeg", ["-c:a", "libmp3lame", "-b:a", "320k"]),
    "m4a": ("audio/mp4", ["-c:a", "aac", "-b:a", "256k", "-movflags", "+faststart"]),
    "rear.m4a": ("audio/mp4", ["-c:a", "aac", "-b:a", "256k"]),
    "alac.m4a": ("audio/mp4", ["-c:a", "alac", "-movflags", "+faststart"]),
    "frag.m4a": (
        "audio/mp4",
        ["-c:a", "aac", "-b:a", "128k", "-movflags", "+frag_keyframe+empty_moov"],
    ),
    "opus": ("audio/ogg", ["-c:a", "libopus", "-b:a", "96k"]),
    "ogg": ("audio/ogg", ["-c:a", "vorbis", "-strict", "-2", "-ac", "2"]),
    "wav": ("audio/wav", ["-c:a", "pcm_s16le"]),
    "oga": ("audio/ogg", ["-c:a", "flac", "-f", "ogg"]),
}


def song_of(
    world: DeliveryWorld, addon: FakeAddon, key: str, fmt: str, *, seconds: int = SECONDS,
    **track: object,
) -> tuple[str, FakeTrack, Path]:  # fmt: skip
    song, fakes, _ = world.placeholder_track(key, [addon], seconds=seconds, **track)
    kind, codec = FORMATS[fmt]
    audio = noise(world.tmp / f"{key}.{fmt.split('.')[-1]}", *codec, seconds=seconds)
    fakes[addon].audio = audio
    fakes[addon].content_type = kind
    return song, fakes[addon], audio


def stream(world: DeliveryWorld, song: str, **params: object) -> httpx.Response:
    return world.client().request("stream", {"id": song, **params})


def state(world: DeliveryWorld, song: str) -> str:
    row = world.server.call(
        lambda: world.services.store.fetchone(
            "SELECT state FROM placeholders WHERE song_id = ?", [song]
        )
    )
    assert row is not None
    return str(row["state"])


def kept(world: DeliveryWorld, song: str, timeout: float = 20.0) -> Path:
    deadline = time.monotonic() + timeout
    while state(world, song) != "delivered":
        assert time.monotonic() < deadline, "the streamed audio was not kept"
        time.sleep(0.1)
    path = world.server.call(
        lambda: world.services.store.fetchone(
            "SELECT path FROM placeholders WHERE song_id = ?", [song]
        )
    )
    return world.services.engine.layout.absolute(str(path["path"]))


def probe(data: bytes, tmp: Path) -> dict[str, str]:
    path = tmp / "probe.bin"
    path.write_bytes(data)
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "stream=codec_name,sample_rate,channels:format=duration", "-of", "default=nw=1",
         str(path)],
        check=True, capture_output=True, text=True,
    ).stdout  # fmt: skip
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def conversions(world: DeliveryWorld):  # type: ignore[no-untyped-def]
    found = world.services.interceptor.conversions
    assert found is not None
    return found


def keep(world: DeliveryWorld, on: bool) -> None:
    retention = world.services.deliverer.retention
    assert retention is not None
    retention.enabled = on


@pytest.mark.parametrize(
    ("fmt", "params", "codec", "identical"),
    [
        ("flac", {"format": "mp3", "maxBitRate": 320}, "mp3", True),
        ("flac", {"format": "opus"}, "opus", False),  # (Ogg serial numbers are random)
        ("mp3", {"format": "mp3", "maxBitRate": 128}, "mp3", False),  # (one frame more)
        ("m4a", {"format": "mp3"}, "mp3", True),
    ],
)
def test_a_conversion_streams_as_navidrome_converts_it(
    world: DeliveryWorld, addon: FakeAddon, fmt: str, params: dict[str, object], codec: str,
    identical: bool,
) -> None:  # fmt: skip
    """The study's pairs: streamed, the song left a placeholder (keep off), its add-on asked
    once; the answer's headers and its bytes are Navidrome's conversion of the song's
    library file (kept afterwards: the file download-first would have served) - byte for
    byte where the study found them identical, else decodable alike."""
    key = f"pair-{fmt}-{codec}-{params.get('maxBitRate', 0)}"
    song, _, audio = song_of(world, addon, key, fmt)
    started = conversions(world).started
    ours = stream(world, song, **params)
    assert ours.status_code == 200 and conversions(world).started == started + 1
    assert "content-length" not in ours.headers and "etag" not in ours.headers
    assert ours.headers["accept-ranges"] == "none"
    assert state(world, song) == "placeholder"
    assert len(addon.requests("stream")) == 1 and len(addon.requests("audio")) == 1
    found = probe(ours.content, world.tmp)
    assert found["codec_name"] == codec
    assert abs(float(found["duration"]) - SECONDS) < 0.5
    # The same request of Navidrome once the song is in the library (kept by a plain play).
    keep(world, True)
    plain = stream(world, song)
    assert plain.content == world.final_form(song, audio)
    kept(world, song)
    theirs = world.nd.client().request("stream", {"id": song, **params})
    assert theirs.status_code == 200
    assert {k: ours.headers.get(k.decode()) for k in NAVIDROME_HEADERS} == {
        k: theirs.headers.get(k.decode()) for k in NAVIDROME_HEADERS
    }
    if identical:
        assert ours.content == theirs.content
    else:
        assert abs(len(ours.content) - len(theirs.content)) < 0.02 * len(theirs.content)
        assert probe(theirs.content, world.tmp)["codec_name"] == codec


def test_a_kept_dash_song_s_conversion_continues_as_the_same_bytes_at_navidrome(
    world: DeliveryWorld, addon: FakeAddon
) -> None:
    """A DASH FLAC served at once as its native file, converted to MP3 128 while it streams,
    with ``keep_streamed_audio`` on: the file kept is the native file the conversion read,
    and Navidrome's conversion of it, which answers the song's later requests once it is
    kept, is the streamed conversion byte for byte - a fresh one, and its cached one by a
    range. A range past the cached conversion's end gets Navidrome's own 416 (Go's text,
    which an app that counts it as audio steps over in 33-byte steps, NaviBeat 1.5)."""
    keep(world, True)
    params = {"format": "mp3", "maxBitRate": 128}
    song, _, _ = world.placeholder_track("dash-mp3-128", [], seconds=10)
    folder = dash_audio("dash-mp3-128", 10)
    addon.add(FakeTrack(isrc=_isrc(world, song), audio=folder / "out.mpd", dash=folder))
    started = conversions(world).started
    ours = stream(world, song, **params)
    assert ours.status_code == 200 and conversions(world).started == started + 1
    assert "content-length" not in ours.headers and ours.headers["accept-ranges"] == "none"
    assert len(addon.requests("mpd")) == 1
    assert kept(world, song).read_bytes() == world.dash_form(song, folder)
    # The song's later requests are Navidrome's: a fresh conversion, then its cached one.
    later = stream(world, song, **params)
    assert later.status_code == 200 and "content-length" not in later.headers
    assert later.content == ours.content
    cached = world.client().request("stream", {"id": song, **params}, headers={"Range": "bytes=0-"})
    assert cached.status_code == 206 and cached.content == ours.content
    size = len(ours.content)
    assert cached.headers["content-range"] == f"bytes 0-{size - 1}/{size}"
    past = world.client().request(
        "stream", {"id": song, **params}, headers={"Range": f"bytes={size}-"}
    )
    assert past.status_code == 416 and past.headers["content-range"] == f"bytes */{size}"
    assert past.content == b"invalid range: failed to overlap\n"
    assert conversions(world).started == started + 1  # none of Shijhon's after the keep
    mp3 = MP3(io.BytesIO(ours.content))
    assert abs(mp3.info.length - 10) < 0.5 and mp3.info.bitrate == 128000


def _isrc(world: DeliveryWorld, song: str) -> str:
    row = world.server.call(
        lambda: world.services.store.fetchone(
            "SELECT isrc FROM placeholders WHERE song_id = ?", [song]
        )
    )
    assert row is not None
    return str(row["isrc"])


def test_a_range_and_the_length_estimate_are_answered_as_navidrome_does(
    world: DeliveryWorld, addon: FakeAddon
) -> None:
    """A range on a fresh conversion gets the whole stream from the start (200); with
    ``estimateContentLength`` the length is Navidrome's estimate."""
    song, _, _ = song_of(world, addon, "range-flac", "flac")
    params = {"format": "mp3", "maxBitRate": 192}
    whole = stream(world, song, **params)
    ranged = world.client().request(
        "stream", {"id": song, **params}, headers={"Range": "bytes=100000-"}
    )
    assert ranged.status_code == 200 and ranged.content == whole.content
    assert "content-range" not in ranged.headers
    named = world.client().request(
        "stream", {"id": song, **params},
        headers={"If-None-Match": '"sf-0123"', "If-Range": '"sf-0123"', "Range": "bytes=10-"},
    )  # fmt: skip
    assert named.status_code == 200 and named.content == whole.content
    estimate = {**params, "estimateContentLength": "true"}
    # (Navidrome's own answer ends short of its estimate: only its headers are read.)
    fresh = world.nd.client().request("stream", {"id": song, **estimate}, stream=True)
    ours = world.client().request("stream", {"id": song, **estimate}, stream=True)
    try:
        assert ours.status_code == 200
        assert ours.headers["content-length"] == fresh.headers["content-length"]
    finally:
        ours.close()
        fresh.close()
    assert state(world, song) == "placeholder"


@pytest.mark.parametrize(
    ("fmt", "params", "headers", "method"),
    [
        ("flac", {"format": "flac"}, {}, "GET"),  # (a FLAC of FLAC is a plain stream)
        ("mp3", {"format": "flac"}, {}, "GET"),
        ("rear.m4a", {"format": "mp3"}, {}, "GET"),
        ("flac", {"format": "mp3", "timeOffset": 5}, {}, "GET"),
        ("flac", {"format": "ogg"}, {}, "GET"),
        ("flac", {"format": "mp3"}, {}, "HEAD"),
    ],
)
def test_what_is_not_streamed_converted_goes_download_first(
    world: DeliveryWorld, addon: FakeAddon, fmt: str, params: dict[str, object],
    headers: dict[str, str], method: str,
) -> None:  # fmt: skip
    """A conversion to FLAC, an M4A whose index follows its audio (ffmpeg would silently
    write nothing), an offset, a format without a built-in transcoding and a probe: as
    before."""
    key = f"fallback-{fmt}-{'-'.join(f'{k}{v}' for k, v in params.items())}-{method}"
    song, _, audio = song_of(world, addon, key, fmt, seconds=6)
    started = conversions(world).started
    answer = world.client().request(
        "stream", {"id": song, **params}, headers=headers, http_method=method
    )
    assert conversions(world).started == started
    if fmt == "flac" and params == {"format": "flac"}:
        assert answer.content == world.final_form(song, audio)
        assert state(world, song) == "placeholder"
        return
    assert answer.status_code == 200
    assert state(world, song) == "delivered"


def test_downloads_stay_download_first(world: DeliveryWorld, addon: FakeAddon) -> None:
    song, _, _ = song_of(world, addon, "download-mp3", "flac", seconds=6)
    started = conversions(world).started
    answer = world.client().request("download", {"id": song, "format": "mp3"})
    assert answer.status_code == 200 and conversions(world).started == started


def test_past_the_limit_a_conversion_goes_download_first(
    world: DeliveryWorld, addon: FakeAddon
) -> None:
    """One conversion at once: a second, while the first runs, is downloaded first rather
    than made to wait; with none allowed, every one is."""
    conversions(world).limit = 1
    slow, _, _ = song_of(world, addon, "limit-slow", "flac", chunk_delay=0.05)
    other, _, _ = song_of(world, addon, "limit-other", "flac", seconds=6)
    client = world.client()
    first = client.request("stream", {"id": slow, "format": "mp3"}, stream=True)
    try:
        assert first.status_code == 200
        chunks = first.iter_bytes()  # (kept: a dropped iterator closes the answer)
        next(chunks)
        assert conversions(world).running == 1
        second = stream(world, other, format="mp3")
        assert second.status_code == 200 and state(world, other) == "delivered"
    finally:
        first.close()
    conversions(world).limit = 0
    third, _, _ = song_of(world, addon, "limit-none", "flac", seconds=6)
    assert stream(world, third, format="opus").status_code == 200
    assert state(world, third) == "delivered"


def test_a_player_with_its_own_settings_goes_download_first(
    world: DeliveryWorld, addon: FakeAddon
) -> None:
    """A bitrate limit set for the app's player in Navidrome applies only through Navidrome."""
    name = "player-settings-app"
    world.nd.client(client=name).ok("ping")  # (the player is registered)
    [player] = [p for p in world.nd.native("GET", "player").json() if p["client"] == name]
    world.nd.native("PUT", f"player/{player['id']}", json={**player, "maxBitRate": 96})
    conversions(world)._settings = None  # (read again at once)
    try:
        song, _, _ = song_of(world, addon, "player-settings", "flac", seconds=6)
        started = conversions(world).started
        answer = world.client(client=name).request("stream", {"id": song, "format": "mp3"})
        assert answer.status_code == 200 and conversions(world).started == started
        assert state(world, song) == "delivered"
    finally:
        world.nd.native("PUT", f"player/{player['id']}", json={**player, "maxBitRate": 0})
        conversions(world)._settings = None


def _raw_request(world: DeliveryWorld, song: str, params: dict[str, object]) -> socket.socket:
    """A request sent on a socket of its own, its headers and a first part of its body read:
    the client leaves when the socket is closed."""
    client = world.client()
    query = urlencode([*client.auth_params(), ("id", song), *params.items()])
    parts = urlsplit(client.base_url)
    sock = socket.create_connection((parts.hostname, parts.port))
    sock.sendall(f"GET /rest/stream?{query} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
    got = b""
    while b"\r\n\r\n" not in got or len(got) < 20000:
        got += sock.recv(65536)
    assert got.startswith(b"HTTP/1.1 200")
    return sock


def test_a_client_that_leaves_stops_the_conversion(world: DeliveryWorld, addon: FakeAddon) -> None:
    """No ffmpeg is left, the add-on's answer is closed and the place is given back."""
    song, track, audio = song_of(world, addon, "leave-flac", "flac", chunk_delay=0.05)
    sock = _raw_request(world, song, {"format": "mp3", "maxBitRate": 128})
    assert len(conversions(world).processes) == 1
    sock.close()
    deadline = time.monotonic() + 5
    while conversions(world).processes or conversions(world).running:
        assert time.monotonic() < deadline, "the conversion went on"
        time.sleep(0.05)
    sent = addon.bytes_sent.get(track.isrc, 0)
    time.sleep(0.5)
    assert addon.bytes_sent.get(track.isrc, 0) == sent < audio.stat().st_size
    assert state(world, song) == "placeholder"


def test_eight_clients_leaving_at_once_leave_nothing_running(
    world: DeliveryWorld, addon: FakeAddon
) -> None:
    conversions(world).limit = 8
    songs = [
        song_of(world, addon, f"leave-many-{n}", "flac", chunk_delay=0.05)[0] for n in range(8)
    ]
    with ThreadPoolExecutor(8) as pool:
        socks = list(pool.map(lambda s: _raw_request(world, s, {"format": "opus"}), songs))
    assert len(conversions(world).processes) == 8
    for sock in socks:
        sock.close()
    deadline = time.monotonic() + 8
    while conversions(world).processes or conversions(world).running:
        assert time.monotonic() < deadline, "conversions went on"
        time.sleep(0.05)


def test_the_song_is_kept_by_the_setting_when_its_answer_ended(
    world: DeliveryWorld, addon: FakeAddon
) -> None:
    """With ``keep_streamed_audio`` the song goes into the library once its answer was
    read to its end, and the file kept is its final form, never the converted output;
    without it, or when the client left before then, nothing is kept."""
    keep(world, True)
    song, _, audio = song_of(world, addon, "keep-on", "flac")
    converted = stream(world, song, format="mp3", maxBitRate=128)
    assert converted.status_code == 200
    path = kept(world, song)
    assert path.read_bytes() == world.final_form(song, audio)
    assert len(addon.requests("audio")) == 1  # nothing asked again for the keep
    left, _, _ = song_of(world, addon, "keep-left", "flac", chunk_delay=0.05)
    _raw_request(world, left, {"format": "mp3"}).close()
    time.sleep(1.5)
    assert state(world, left) == "placeholder"
    keep(world, False)
    off, _, _ = song_of(world, addon, "keep-off", "flac")
    assert stream(world, off, format="mp3").status_code == 200
    time.sleep(1.5)
    assert state(world, off) == "placeholder"


def test_a_later_plain_request_of_the_song_gets_the_same_final_form(
    world: DeliveryWorld, addon: FakeAddon
) -> None:
    song, _, audio = song_of(world, addon, "then-plain", "flac", seconds=6)
    assert stream(world, song, format="opus").status_code == 200
    plain = stream(world, song)
    assert plain.content == world.final_form(song, audio)
    assert len(addon.requests("stream")) == 1  # the play's own link


def test_a_streamed_conversion_takes_nothing_from_the_hour_s_allowance(
    world: DeliveryWorld, addon: FakeAddon
) -> None:
    limits = world.services.download_first.limits
    assert limits is not None
    saved = limits.per_hour
    limits.per_hour = 2
    limits._users.clear()
    try:
        song, _, _ = song_of(world, addon, "allowance", "flac", seconds=6)
        assert stream(world, song, format="mp3", maxBitRate=128).status_code == 200
        assert state(world, song) == "placeholder"
        assert all(r.allowance > 1.99 for r in limits._users.values())
    finally:
        limits.per_hour = saved
        limits._users.clear()


def _first_byte(world: DeliveryWorld, song: str, params: dict[str, object]) -> float:
    began = time.monotonic()
    answer = world.client().request("stream", {"id": song, **params}, stream=True)
    try:
        assert answer.status_code == 200
        chunks = answer.iter_bytes()
        next(chunks)
        first = time.monotonic() - began
        for _ in chunks:
            pass
    finally:
        answer.close()
    return first


def test_the_first_byte_comes_long_before_download_first_s(
    world: DeliveryWorld, addon: FakeAddon, record_property: pytest.RecordProperty
) -> None:
    """The study's typical add-on (0.8 s to its first byte, about 3 MB/s), FLAC to MP3 320:
    streamed, the first byte comes soon after the add-on's; download-first waits for the
    whole file first (the study: 0.86 s against 9.9 s for four minutes)."""
    track = {"first_byte_delay": 0.8, "chunk_delay": 16384 / 3_000_000}
    streamed, first_download = [], []
    for n in range(3):
        song, _, _ = song_of(world, addon, f"timing-streamed-{n}", "flac", seconds=60, **track)
        streamed.append(_first_byte(world, song, {"format": "mp3", "maxBitRate": 320}))
    conversions(world).limit = 0
    for n in range(3):
        song, _, _ = song_of(world, addon, f"timing-download-{n}", "flac", seconds=60, **track)
        first_download.append(_first_byte(world, song, {"format": "mp3", "maxBitRate": 320}))
    ours, before = statistics.median(streamed), statistics.median(first_download)
    record_property("streamed_first_byte", round(ours, 3))
    record_property("download_first_first_byte", round(before, 3))
    print(
        f"\nfirst byte, 60 s FLAC to MP3 320: streamed {streamed}, download-first {first_download}"
    )
    assert ours < 1.6 and ours < before / 2


def test_a_conversion_that_fails_before_its_first_bytes_goes_download_first(
    world: DeliveryWorld, addon: FakeAddon
) -> None:
    """ffmpeg ends with nothing (a stand-in that fails at once): the same request is
    downloaded first and converted by Navidrome, nothing sent before."""
    song, _, _ = song_of(world, addon, "ffmpeg-fails", "flac", seconds=6)
    saved = conversions(world).ffmpeg
    conversions(world).ffmpeg = "false"
    try:
        answer = stream(world, song, format="mp3", maxBitRate=128)
    finally:
        conversions(world).ffmpeg = saved
    assert answer.status_code == 200 and answer.headers["content-type"] == "audio/mpeg"
    assert state(world, song) == "delivered"
    assert not conversions(world).processes and conversions(world).running == 0


# --- findings of the review (2026-11-27) --------------------------------------------


def test_a_condition_naming_the_original_never_picks_it_for_a_conversion(
    world: DeliveryWorld, addon: FakeAddon
) -> None:
    """The original's real ``sf-`` tag in ``If-None-Match`` or ``If-Range`` of an MP3
    request: never a 304 or the original's bytes - before the song is in the library
    (converted as it streams) and after a download put it there while the original is
    still held (Navidrome's conversion, its conditions its own)."""
    song, _, audio = song_of(world, addon, "real-tag", "flac", seconds=10)
    original = stream(world, song)
    tag = original.headers["etag"]
    assert tag.startswith('"sf-') and original.content == world.final_form(song, audio)
    for name in ("If-None-Match", "If-Range"):
        answer = world.client().request(
            "stream", {"id": song, "format": "mp3"}, headers={"Range": "bytes=10-", name: tag}
        )
        assert answer.status_code == 200 and "etag" not in answer.headers, name
        assert answer.headers["content-type"] == "audio/mpeg", name
    assert world.client(client="downloader").request("download", {"id": song}).status_code == 200
    assert state(world, song) == "delivered"
    for name in ("If-None-Match", "If-Range"):
        answer = world.client().request(
            "stream", {"id": song, "format": "mp3"}, headers={"Range": "bytes=10-", name: tag}
        )
        assert answer.status_code == 200 and "etag" not in answer.headers, name
        assert answer.headers["content-type"] == "audio/mpeg", name
        assert answer.content != original.content[10:]
    # A plain request naming it by its strong ETag is still answered from the original.
    plain = world.client().request(
        "stream", {"id": song}, headers={"Range": "bytes=10-", "If-Range": tag}
    )
    assert plain.status_code == 206 and plain.content == original.content[10:]


def test_another_listener_never_changes_the_original_of_a_converted_play(
    world: DeliveryWorld, addon: FakeAddon
) -> None:
    """A converted play's original is the listener's play of the song as it is: after its
    held audio is let go of and its link expired, another listener's play of a new file
    does not give the first listener's next range that file's bytes."""
    from tests.acceptance.test_K_final_form_files import expire_link
    from tests.acceptance.test_K_final_form_http import let_go

    song, track, audio = song_of(world, addon, "other-listener", "flac", seconds=10)
    reference = world.final_form(song, audio)
    assert stream(world, song, format="mp3").status_code == 200
    let_go(world)
    restore = expire_link(world)
    try:
        track.audio = world.audio("other-listener-new", seconds=10)
        second = world.client(client="second").request("stream", {"id": song})
        assert second.status_code == 200 and second.content != reference
        later = world.client().request("stream", {"id": song}, headers={"Range": "bytes=100-"})
        assert later.content != second.content[100:]
    finally:
        restore()


@pytest.mark.parametrize("warm", [False, True])
def test_a_bounded_range_from_the_start_is_converted_whole(
    world: DeliveryWorld, addon: FakeAddon, warm: bool
) -> None:
    """``Range: bytes=0-1`` (a probe from the start) on a conversion: the whole conversion
    from the start, as Navidrome answers a fresh one - cold (nothing read of the song) and
    warm (its audio's format known) - nothing put in the library."""
    song, _, _ = song_of(world, addon, f"two-bytes-{warm}", "flac", seconds=6)
    if warm:
        assert stream(world, song).status_code == 200
    started = conversions(world).started
    answer = world.client().request(  # (cold: the song's first request)
        "stream", {"id": song, "format": "mp3"}, headers={"Range": "bytes=0-1"}
    )
    assert answer.status_code == 200 and conversions(world).started == started + 1
    assert state(world, song) == "placeholder"
    if not warm:
        assert len(addon.requests("audio")) == 1
    whole = stream(world, song, format="mp3")
    assert answer.content == whole.content
    # As it is, a range is honored (opened anew).
    plain = world.client().request(
        "stream", {"id": song, "format": "flac"}, headers={"Range": "bytes=0-1"}
    )
    assert plain.status_code == 206 and len(plain.content) == 2


def test_a_known_conversion_does_not_wait_for_the_hour_s_downloads(
    world: DeliveryWorld, addon: FakeAddon
) -> None:
    """With fetches ahead not told apart (``ahead_window_seconds`` 0, as here) and the
    hour's downloads used up, a conversion of a song whose format is known is a play: it
    waits for no download turn."""
    limits = world.services.download_first.limits
    assert limits is not None
    saved = limits.per_hour, limits.hour
    limits.per_hour, limits.hour = 1, 60.0
    limits._users.clear()
    try:
        first, _, _ = song_of(world, addon, "allowance-used", "flac", seconds=6)
        assert world.client().request("download", {"id": first}).status_code == 200
        song, _, _ = song_of(world, addon, "allowance-play", "flac", seconds=6)
        assert stream(world, song).status_code == 200  # (its format known)
        began = time.monotonic()
        answer = stream(world, song, format="mp3", maxBitRate=128)
        assert answer.status_code == 200 and answer.headers["accept-ranges"] == "none"
        assert time.monotonic() - began < 10
    finally:
        limits.per_hour, limits.hour = saved
        limits._users.clear()


def _owned(world: DeliveryWorld, name: str, data: bytes, query: str = "") -> dict[str, object]:
    """``data`` as an owned file of the test Navidrome: its bitrate and length there."""
    folder = world.nd.music / "Parity Band" / "Parity Record"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(data)
    world.nd.scan(targets=["Parity Band/Parity Record"])
    found = world.nd.native("GET", "song", params={"_end": 5000}).json()
    [song] = [s for s in found if str(s.get("path", "")).endswith(f"Parity Record/{name}")]
    return {"bitRate": song.get("bitRate", 0), "duration": song["duration"]}


@pytest.mark.parametrize(
    ("name", "codec", "seconds"),
    [
        ("padded.flac", ["-c:a", "flac"], 10),
        ("cbr.mp3", ["-c:a", "libmp3lame", "-b:a", "192k"], 10),
        ("vbr.mp3", ["-c:a", "libmp3lame", "-q:a", "2"], 10),
        ("aac.m4a", ["-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart"], 10),
        ("alac.m4a", ["-c:a", "alac", "-movflags", "+faststart"], 10),
        ("pcm.wav", ["-c:a", "pcm_s16le"], 10),
    ],
)
def test_the_source_is_read_as_navidrome_reads_the_file(
    world: DeliveryWorld, name: str, codec: list[str], seconds: int
) -> None:
    """TagLib's bitrate and length, as the test Navidrome reports them for the same file,
    from the file's first bytes and its size."""
    from mutagen.flac import FLAC

    from shijhon.delivery import conversion_source

    path = noise(world.tmp / f"parity-{name}", *codec, seconds=seconds)
    if name.endswith(".flac"):
        FLAC(path).save(padding=lambda _: 512 * 1024)
    data = path.read_bytes()
    found = conversion_source.read(data[: 1024 * 1024], len(data), False)
    assert isinstance(found, conversion_source.Source), found
    theirs = _owned(world, f"Parity {name}", data)
    assert found.kbps == theirs["bitRate"], name
    assert found.seconds is not None
    assert abs(found.seconds - float(theirs["duration"])) < 1e-5, name  # type: ignore[arg-type]


@pytest.mark.parametrize("side", ["below", "above"])
def test_a_bitrate_alone_is_decided_by_the_library_file_s_bitrate(
    world: DeliveryWorld, addon: FakeAddon, side: str
) -> None:
    """A FLAC tone with a large padding (gone in its library file) and an ALAC M4A, a
    bitrate limit below or just above what Navidrome reads of the library file: converted
    (to Opus, Navidrome's downsampling format) or served as it is, as Navidrome does -
    nothing put in the library either way."""
    from mutagen.flac import FLAC

    for fmt in ("flac", "alac.m4a"):
        song, track, audio = song_of(world, addon, f"cap-{fmt}-{side}", fmt, seconds=10)
        if fmt == "flac":
            audio = world.audio(f"cap-tone-{side}", "flac", seconds=10)
            FLAC(audio).save(padding=lambda _: 512 * 1024)
            track.audio = audio
        library = world.final_form(song, audio)
        found = _owned(world, f"Cap {fmt} {side}.{fmt.split('.')[-1]}", library)
        rate = int(found["bitRate"])  # type: ignore[call-overload]
        # (Below: a limit Opus can encode at; above: just past the library file's.)
        cap = (64 if fmt != "flac" else rate - 20) if side == "below" else rate + 20
        answer = stream(world, song, maxBitRate=cap)
        assert answer.status_code == 200
        expected = "audio/ogg" if side == "below" else track.content_type
        assert answer.headers["content-type"] == expected, (fmt, rate, cap)
        assert state(world, song) == "placeholder", fmt


@pytest.mark.parametrize(
    ("fmt", "params", "streams"),
    [
        ("wav", {"format": "mp3"}, True),
        ("oga", {"format": "mp3"}, True),  # (lossless: the format's default bitrate)
        # A lossy Ogg or fragmented source's own bitrate is only known from the whole file:
        # Navidrome decides, whatever limit is asked (an estimate decides nothing).
        ("opus", {"format": "mp3", "maxBitRate": 64}, False),
        ("opus", {"format": "mp3"}, False),
        ("opus", {"maxBitRate": 73}, False),
        ("ogg", {"format": "mp3", "maxBitRate": 48}, False),
        ("frag.m4a", {"format": "mp3", "maxBitRate": 64}, False),
    ],
)
def test_other_sources_ffmpeg_reads_from_a_pipe(
    world: DeliveryWorld, addon: FakeAddon, fmt: str, params: dict[str, object], streams: bool
) -> None:
    """PCM WAV and an Ogg FLAC are converted as they stream; a lossy Ogg Opus or Vorbis or
    a fragmented MP4, whose bitrate as Navidrome reads it only the whole file tells, go
    download-first, so that Navidrome decides exactly."""
    key = f"pipe-{fmt}-{'-'.join(f'{k}{v}' for k, v in params.items())}"
    song, _, _ = song_of(world, addon, key, fmt, seconds=10)
    started = conversions(world).started
    answer = stream(world, song, **params)
    assert answer.status_code == 200
    assert (conversions(world).started == started + 1) is streams
    if streams:
        assert answer.headers["content-type"] == "audio/mpeg"
        assert state(world, song) == "placeholder"
        found = probe(answer.content, world.tmp)
        assert found["codec_name"] == "mp3" and abs(float(found["duration"]) - 10) < 0.5


def test_the_length_is_the_library_file_s(world: DeliveryWorld, addon: FakeAddon) -> None:
    """A placeholder of ten seconds whose add-on's audio is eleven: the conversion's
    length and estimate are those of the library file, as Navidrome's conversion of it
    states them."""
    song, track, _ = song_of(world, addon, "longer", "flac", seconds=10)
    track.audio = noise(world.tmp / "longer-11.flac", *FORMATS["flac"][1], seconds=11)
    params = {"format": "mp3", "maxBitRate": 128, "estimateContentLength": "true"}
    ours = world.client().request("stream", {"id": song, **params}, stream=True)
    ours.close()
    keep(world, True)
    assert stream(world, song).status_code == 200
    kept(world, song)
    theirs = world.nd.client().request("stream", {"id": song, **params}, stream=True)
    theirs.close()
    assert ours.headers["x-content-duration"] == theirs.headers["x-content-duration"] == "11"
    assert ours.headers["content-length"] == theirs.headers["content-length"]


def test_a_short_quiet_conversion_is_no_failure(world: DeliveryWorld, addon: FakeAddon) -> None:
    """Two seconds of silence to Opus is a few hundred bytes: streamed, not download-first."""
    song, track, _ = song_of(world, addon, "quiet", "flac", seconds=2)
    path = world.tmp / "quiet.flac"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "lavfi", "-i",
         "anullsrc=r=44100:cl=stereo", "-t", "2", "-c:a", "flac", str(path)],
        check=True,
    )  # fmt: skip
    track.audio = path
    started = conversions(world).started
    answer = stream(world, song, format="opus")
    assert answer.status_code == 200 and conversions(world).started == started + 1
    assert state(world, song) == "placeholder"


def test_ffmpeg_that_does_not_start_goes_download_first(
    world: DeliveryWorld, addon: FakeAddon
) -> None:
    song, _, _ = song_of(world, addon, "no-ffmpeg", "flac", seconds=6)
    saved = conversions(world).ffmpeg
    conversions(world).ffmpeg = "/nonexistent/ffmpeg"
    try:
        answer = stream(world, song, format="mp3")
    finally:
        conversions(world).ffmpeg = saved
    assert answer.status_code == 200 and answer.headers["content-type"] == "audio/mpeg"
    assert state(world, song) == "delivered"
    assert conversions(world).running == 0


def test_a_conversion_never_called_gives_its_answer_and_place_back(
    world: DeliveryWorld, addon: FakeAddon
) -> None:
    """With one opening at the add-on: a conversion decided whose reply is never called
    (the request ended otherwise) closes its answer and gives its place back, so the next
    request can open the song at once."""
    import gc

    song, _, _ = song_of(world, addon, "never-called", "flac", seconds=6)
    interceptor = world.services.interceptor

    async def decide() -> None:
        from shijhon.delivery.converting import Run
        from shijhon.delivery.download_first import track_of

        row = await interceptor._row(song)
        track = track_of(row)
        opened = await world.services.deliverer.open(track, None)
        call_query = f"id={song}&format=mp3&c=app".encode()
        from shijhon.proxy.params import RestCall

        call = RestCall.build("stream", "GET", b"/rest/stream", call_query, [], None)
        opening = interceptor._opening(call, track, False, ("admin", "app"))
        run = await interceptor._streamed(
            call, track, ("admin", "app"), ("mp3", 0), opened, None, opening
        )
        assert isinstance(run, Run)
        assert conversions(world).running == 1
        del run
        gc.collect()
        await anyio.sleep(0.2)

    world.server.call(decide)
    assert conversions(world).running == 0
    assert stream(world, song, format="mp3").status_code == 200


# --- findings of the delta review (2026-11-27) --------------------------------------


def test_a_newer_start_keeps_its_own_file_over_an_older_conversion(
    world: DeliveryWorld, addon: FakeAddon
) -> None:
    """A conversion decided, waiting for its first output (a slow source), while the same
    listener plays the song anew from a new file: the older conversion does not make the
    listener's play the older original - its next range is the newer file's."""
    from tests.acceptance.test_K_final_form_files import expire_link
    from tests.acceptance.test_K_final_form_http import let_go

    song, track, _ = song_of(world, addon, "newer-start", "flac", seconds=10, chunk_delay=0.4)
    client = world.client()
    with ThreadPoolExecutor(1) as pool:
        converted = pool.submit(stream, world, song, format="mp3")
        deadline = time.monotonic() + 10
        while conversions(world).running == 0:
            assert time.monotonic() < deadline and not converted.done()
            time.sleep(0.02)
        let_go(world)
        restore = expire_link(world)
        try:
            track.chunk_delay = 0.0
            track.audio = world.audio("newer-start-new", seconds=10)
            newer = client.request("stream", {"id": song})
            assert newer.status_code == 200
        finally:
            restore()
        assert converted.result().status_code == 200
    later = client.request("stream", {"id": song}, headers={"Range": "bytes=100-"})
    assert later.status_code == 206 and later.content == newer.content[100:]


def test_a_satisfied_limit_answers_a_held_file_s_conditions_as_no_limit(
    world: DeliveryWorld, addon: FakeAddon
) -> None:
    """A held fast-start M4A named by its own tag, after a download put the song in the
    library: a limit it already meets is the same request as none - its 304 stays."""
    song, _, _ = song_of(world, addon, "held-m4a-limit", "m4a", seconds=8)
    original = stream(world, song)
    tag = original.headers["etag"]
    assert tag.startswith('"sf-')
    assert world.client(client="downloader").request("download", {"id": song}).status_code == 200
    assert state(world, song) == "delivered"
    headers = {"If-None-Match": tag, "Range": "bytes=50-100"}
    for params in ({}, {"format": "m4a"}, {"format": "m4a", "maxBitRate": 500}):
        answer = world.client().request("stream", {"id": song, **params}, headers=headers)
        assert answer.status_code == 304, params


def test_an_add_on_that_breaks_off_while_its_audio_is_told_is_no_server_error(
    world: DeliveryWorld, addon: FakeAddon
) -> None:
    """A WAVE file whose audio begins past a large chunk, the add-on closing after 32 KiB of
    a longer answer: download-first continues (here it fails too) - never an HTTP 500."""
    song, track, audio = song_of(world, addon, "broken-probe", "wav", seconds=6)
    data = audio.read_bytes()
    at = data.index(b"data")
    padded = audio.with_name("broken-probe-padded.wav")
    filler = b"JUNK" + (100_000).to_bytes(4, "little") + bytes(100_000)
    body = data[12:at] + filler + data[at:]
    padded.write_bytes(b"RIFF" + (len(body) + 4).to_bytes(4, "little") + b"WAVE" + body)
    track.audio, track.truncate_after = padded, 32_768
    answer = stream(world, song, format="mp3")
    assert answer.status_code == 200
    assert conversions(world).running == 0


def test_a_known_file_served_as_it_is_does_not_wait_for_the_hour_s_downloads(
    world: DeliveryWorld, addon: FakeAddon
) -> None:
    limits = world.services.download_first.limits
    assert limits is not None
    saved = limits.per_hour, limits.hour
    limits.per_hour, limits.hour = 1, 60.0
    limits._users.clear()
    try:
        first, _, _ = song_of(world, addon, "as-is-allowance-used", "flac", seconds=6)
        assert world.client().request("download", {"id": first}).status_code == 200
        song, _, audio = song_of(world, addon, "as-is-allowance-play", "mp3", seconds=6)
        assert stream(world, song).status_code == 200  # (its format known)
        began = time.monotonic()
        answer = stream(world, song, format="mp3", maxBitRate=999)
        assert answer.status_code == 200 and answer.content == world.final_form(song, audio)
        assert time.monotonic() - began < 10
    finally:
        limits.per_hour, limits.hour = saved
        limits._users.clear()


def test_a_failure_after_the_place_is_taken_gives_it_back(
    world: DeliveryWorld, addon: FakeAddon, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run cannot be made after its place was taken (a fault injected): the place is
    given back and the request goes download-first - no HTTP 500, no place held."""
    song, _, _ = song_of(world, addon, "run-fails", "flac", seconds=6)

    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("injected")

    monkeypatch.setattr(conversions(world), "run", broken)
    answer = stream(world, song, format="mp3")
    assert answer.status_code == 200 and conversions(world).running == 0
    assert state(world, song) == "delivered"

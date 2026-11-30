"""Headless Chromium checks: what a web player (an HTML audio element, as in Electron apps)
does with Shijhon's answers. Server responses alone do not establish client behavior; these
checks are automated and do not replace trying real apps.

Playwright is no dependency of the project: these run only where it is installed -
``uv run --with playwright pytest tests/client/test_chromium.py``, its browser installed
with ``uv run --with playwright python -m playwright install chromium --only-shell`` (and
``PLAYWRIGHT_BROWSERS_PATH`` where it went) -; skipped elsewhere.
"""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import NavidromeFactory
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.fake_addon import FakeAddon, FakeTrack
from tests.harness.logs import collected

pw = pytest.importorskip("playwright.sync_api")
pytestmark = [pytest.mark.client]

SECONDS = 60  # pink noise: several megabytes, more than the browser reads ahead at once

PAGE = """
window.events = [];
const el = new Audio(); el.preload = 'auto'; document.body.appendChild(el);
for (const e of ['loadstart','stalled','waiting','playing','pause','error','ended','seeking',
                 'seeked','loadedmetadata','canplay','suspend'])
  el.addEventListener(e, () => window.events.push([e, Math.round(el.currentTime * 10) / 10,
    el.error ? el.error.code : null]));
window.el = el; 0;
"""


@pytest.fixture(scope="module")
def world(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[DeliveryWorld]:
    with delivery_world(
        navidrome_factory(), tmp_path_factory.mktemp("chromium"), warm_ahead_depth=0
    ) as w:
        yield w


@pytest.fixture
def a(world: DeliveryWorld) -> Iterator[FakeAddon]:
    world.clear_sources()
    addon = world.addon("A")
    world.add_source(addon)
    yield addon
    world.clear_sources()
    world.services.deliverer.settings.pin_ttl_seconds = 1800.0


def noise(world: DeliveryWorld, key: str) -> Path:
    path = world.tmp / f"{key}.flac"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
         f"anoisesrc=d={SECONDS}:c=pink:a=0.3:r=44100", "-ac", "2", "-c:a", "flac", str(path)],
        check=True,
    )  # fmt: skip
    return path


def song(world: DeliveryWorld, a: FakeAddon, key: str) -> tuple[str, FakeTrack]:
    found, _, _ = world.placeholder_track(key, [], seconds=SECONDS)
    row = world.server.call(
        lambda: world.services.store.fetchone(
            "SELECT isrc FROM placeholders WHERE song_id = ?", [found]
        )
    )
    assert row is not None
    fake = a.add(FakeTrack(isrc=str(row["isrc"]), audio=noise(world, key), chunk_delay=0.002))
    return found, fake


def url(world: DeliveryWorld, song_id: str) -> str:
    client = world.client(client="web-player")
    query = "&".join(f"{k}={v}" for k, v in client.auth_params())
    return f"{world.server.base_url}/rest/stream.view?id={song_id}&{query}"


def loaded_ahead_then_played(world: DeliveryWorld, a: FakeAddon, key: str) -> list[Any]:
    """A web player loads a song ahead (not playing it), the song's link then expires and
    the add-on gives no new one; the player plays it, and the listener seeks past what the
    player has read. Returns the audio element's events."""
    song_id, fake = song(world, a, key)
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
        try:
            page = browser.new_page()
            page.goto(f"{world.server.base_url}/rest/ping.view")
            page.evaluate(PAGE)
            page.evaluate(f"el.src = {json.dumps(url(world, song_id))};")
            time.sleep(4)  # loaded ahead, while another song plays
            world.services.deliverer.settings.pin_ttl_seconds = 0.0  # its link expired
            fake.stream_status = 503  # and the add-on gives no new one
            fake.expire_after = 0  # (nor does the old one work)
            page.evaluate("el.play();")
            time.sleep(1)
            page.evaluate(f"el.currentTime = {SECONDS * 0.7};")
            time.sleep(4)
            events: list[Any] = page.evaluate("window.events")
            events.append(["at", page.evaluate("el.currentTime"), None])
            return events
        finally:
            browser.close()


def test_a_song_loaded_ahead_plays_on_after_its_link_expired(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """Shijhon read the song on while the player waited, and serves the seek from that: no
    media error (which a web player retries from the song's start, then pauses on)."""
    events = loaded_ahead_then_played(world, a, "chromium-ahead")
    assert not [e for e in events if e[0] == "error"], events
    assert events[-1][1] > SECONDS * 0.7 + 1, events  # it plays on after the seek


def test_a_song_loaded_ahead_and_kept_plays_on_from_the_file_the_player_has(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """A web player loads a song ahead; Shijhon keeps it in the library meanwhile, and the
    same app asks for the whole song once more elsewhere - the library's file, as a new
    play gets. The player then plays what it loaded and seeks past it: its cache asks for
    the rest of the file it has by that file's entity tag, and gets that file - no media
    error. (An M4A is kept as the file the player was sent; when the library's copy was
    another file, its bytes at those offsets were a media error, and a reload reused the
    cached start and failed again.)"""
    retention = world.services.deliverer.retention
    assert retention is not None
    seconds = 400  # AAC of some ten megabytes: more than the browser reads ahead
    found, _, _ = world.placeholder_track("chromium-kept", [], seconds=seconds)
    row = world.server.call(
        lambda: world.services.store.fetchone(
            "SELECT isrc FROM placeholders WHERE song_id = ?", [found]
        )
    )
    assert row is not None
    audio = world.tmp / "chromium-kept.m4a"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
         f"anoisesrc=d={seconds}:c=pink:a=0.3:r=44100", "-ac", "2", "-c:a", "aac", "-b:a", "320k",
         "-movflags", "+faststart", str(audio)],
        check=True,
    )  # fmt: skip
    a.add(FakeTrack(isrc=str(row["isrc"]), audio=audio, content_type="audio/mp4"))

    def state() -> str:
        now = world.server.call(
            lambda: world.services.store.fetchone(
                "SELECT state FROM placeholders WHERE song_id = ?", [found]
            )
        )
        assert now is not None
        return str(now["state"])

    retention.enabled = True
    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
            try:
                page = browser.new_page()
                page.goto(f"{world.server.base_url}/rest/ping.view")
                page.evaluate(PAGE)
                page.evaluate(f"el.src = {json.dumps(url(world, found))};")
                deadline = time.monotonic() + 30
                while state() != "delivered":  # read on to its end, and kept
                    assert time.monotonic() < deadline, "the song was not kept"
                    time.sleep(0.2)
                again = world.client(client="web-player").request("stream", {"id": found})
                assert again.status_code == 200 and "etag" not in again.headers  # the library's
                page.evaluate("el.play();")
                time.sleep(1)
                page.evaluate(f"el.currentTime = {seconds * 0.7};")
                time.sleep(4)
                events: list[Any] = page.evaluate("window.events")
                at = page.evaluate("el.currentTime")
            finally:
                browser.close()
    finally:
        retention.enabled = False
    assert not [e for e in events if e[0] == "error"], events
    assert at > seconds * 0.7 + 1, events  # it plays on after the seek


def test_a_song_kept_while_a_web_player_holds_part_of_it_is_one_file_for_every_app(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """A web player loads a song ahead and Shijhon keeps it meanwhile. What the player was
    sent is the song's library file already (its final form), so the keep changes nothing
    under it: another app's requests after the keep - a bare range, the whole file - get
    the identical bytes, and the player plays on and seeks past what it read, with no
    media error."""
    retention = world.services.deliverer.retention
    assert retention is not None
    seconds = 200  # an MP3 of some 8 megabytes: more than the browser reads ahead
    found, _, _ = world.placeholder_track("chromium-one-file", [], seconds=seconds)
    row = world.server.call(
        lambda: world.services.store.fetchone(
            "SELECT isrc FROM placeholders WHERE song_id = ?", [found]
        )
    )
    assert row is not None
    audio = world.tmp / "chromium-one-file.mp3"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
         f"anoisesrc=d={seconds}:c=pink:a=0.3:r=44100", "-ac", "2", "-c:a", "libmp3lame",
         "-b:a", "320k", str(audio)],
        check=True,
    )  # fmt: skip
    a.add(FakeTrack(isrc=str(row["isrc"]), audio=audio, content_type="audio/mpeg"))
    expected = world.final_form(found, audio)

    def kept() -> Path | None:
        now = world.server.call(
            lambda: world.services.store.fetchone(
                "SELECT state, path FROM placeholders WHERE song_id = ?", [found]
            )
        )
        assert now is not None
        if now["state"] != "delivered":
            return None
        return world.services.engine.layout.absolute(str(now["path"]))

    retention.enabled = True
    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
            try:
                page = browser.new_page()
                page.goto(f"{world.server.base_url}/rest/ping.view")
                page.evaluate(PAGE)
                page.evaluate(f"el.src = {json.dumps(url(world, found))};")
                deadline = time.monotonic() + 30
                while (path := kept()) is None:  # read on to its end, and kept
                    assert time.monotonic() < deadline, "the song was not kept"
                    time.sleep(0.2)
                assert path.read_bytes() == expected  # kept as it was served
                other = world.client(client="another-app")
                middle = len(expected) // 2
                piece = other.request(
                    "stream", {"id": found}, headers={"range": f"bytes={middle}-"}
                )
                assert piece.status_code == 206 and piece.content == expected[middle:]
                assert other.request("stream", {"id": found}).content == expected
                page.evaluate("el.play();")
                time.sleep(1)
                page.evaluate(f"el.currentTime = {seconds * 0.7};")
                time.sleep(4)
                events: list[Any] = page.evaluate("window.events")
                at = page.evaluate("el.currentTime")
            finally:
                browser.close()
    finally:
        retention.enabled = False
    assert not [e for e in events if e[0] == "error"], events
    assert at > seconds * 0.7 + 1, events  # it plays on after the seek


LISTEN = """
window.heard = new AudioContext();
const tapped = heard.createMediaElementSource(el);
window.ear = heard.createAnalyser(); tapped.connect(ear); ear.connect(heard.destination);
window.level = () => {
  const data = new Float32Array(ear.fftSize); ear.getFloatTimeDomainData(data);
  let sum = 0; for (const v of data) sum += v * v;
  return Math.sqrt(sum / data.length);
};
heard.resume(); 0;
"""


def test_a_seek_past_what_was_read_fetches_and_decodes_the_bytes_at_its_target(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """A seek's answer is checked where it lands: the song is silent for its first two
    minutes and a tone after that, and its add-on sends it slowly, so the player holds
    only its start. After a seek into the tone the player has asked Shijhon for a range
    that starts in the file's later part - bytes it did not have -, got it as a range of
    the same file (its tag, its size), and decoded it: the tone is what comes out."""
    quiet, tone = 120, 80
    found, _, _ = world.placeholder_track("chromium-seek-target", [], seconds=quiet + tone)
    row = world.server.call(
        lambda: world.services.store.fetchone(
            "SELECT isrc FROM placeholders WHERE song_id = ?", [found]
        )
    )
    assert row is not None
    audio = world.tmp / "chromium-seek-target.mp3"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", f"anullsrc=r=44100:cl=stereo:d={quiet}",
         "-f", "lavfi", "-i", f"sine=frequency=1000:sample_rate=44100:duration={tone}",
         "-filter_complex", "[1:a]aformat=channel_layouts=stereo[t];[0:a][t]concat=n=2:v=0:a=1",
         "-c:a", "libmp3lame", "-b:a", "320k", str(audio)],
        check=True,
    )  # fmt: skip
    # (Some 400 kB a second: after a few seconds the player has a fraction of the file.)
    a.add(
        FakeTrack(isrc=str(row["isrc"]), audio=audio, content_type="audio/mpeg", chunk_delay=0.04)
    )
    expected = world.final_form(found, audio)
    total = len(expected)
    answers: list[tuple[str, int, dict[str, str]]] = []
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
        try:
            page = browser.new_page()
            page.on(
                "response",
                lambda r: (
                    answers.append((r.request.headers.get("range", ""), r.status, dict(r.headers)))
                    if "stream.view" in r.url
                    else None
                ),
            )
            page.goto(f"{world.server.base_url}/rest/ping.view")
            page.evaluate(PAGE)
            page.evaluate(LISTEN)
            page.evaluate(f"el.src = {json.dumps(url(world, found))};")
            page.evaluate("el.play();")
            time.sleep(3)
            before = page.evaluate("level()")
            buffered = page.evaluate(
                "el.buffered.length ? el.buffered.end(el.buffered.length - 1) : 0"
            )
            asked_before = len(answers)
            target = quiet + tone * 0.5
            page.evaluate(f"el.currentTime = {target};")
            time.sleep(4)
            after = page.evaluate("level()")
            at = page.evaluate("el.currentTime")
            events: list[Any] = page.evaluate("window.events")
        finally:
            browser.close()
    assert not [e for e in events if e[0] == "error"], events
    assert buffered < quiet and before < 0.01, (buffered, before)  # (it had only silence)
    # The request the seek made: a range that starts in the tone's part of the file.
    seeks = [
        (int(asked.removeprefix("bytes=").split("-")[0]), status, headers)
        for asked, status, headers in answers[asked_before:]
        if asked.startswith("bytes=") and asked.removeprefix("bytes=").split("-")[0].isdigit()
    ]
    landed = [found for found in seeks if found[0] > total * quiet / (quiet + tone)]
    assert landed, answers
    start, status, headers = landed[0]
    assert status == 206 and headers["content-range"].startswith(f"bytes {start}-")
    assert headers["content-range"].endswith(f"/{total}") and headers["etag"].startswith('"sf-')
    # ... and what it got there was decoded and is playing: the tone, not silence.
    assert after > 0.05, (before, after)
    assert at > target + 1, events


SET_ASIDE = """
document.body.insertAdjacentHTML('beforeend', '<div style="display:none">'
  + '<audio id="p1" preload="auto" crossorigin="anonymous"></audio>'
  + '<audio id="p2" preload="auto" crossorigin="anonymous"></audio></div>');
window.p1 = document.getElementById('p1'); window.p2 = document.getElementById('p2');
window.events = [];
for (const el of [p1, p2])
  for (const e of ['playing', 'error', 'ended', 'stalled', 'waiting'])
    el.addEventListener(e, () => window.events.push([el.id, e, el.error ? el.error.code : null]));
0;
"""


def test_a_song_set_aside_after_loading_ahead_and_kept_plays_from_its_start_asked_again(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """A web player (two audio elements, as music apps' players have them) loads the next
    song ahead and sets it aside: after some seconds the browser suspends it and lets the
    blocks it read go (the file's start last), so when the song plays some 100 s later it
    asks for its start again, naming no file (``bytes=0-``). Shijhon kept the song in the
    library meanwhile: that start is of the file the browser has, and the song plays - no
    media error. (An MP3 is kept as the file the player was sent; when the library's copy
    was another file, tagged, its start joined to what the browser kept was a media error,
    and the song stuck.)"""
    retention = world.services.deliverer.retention
    assert retention is not None
    # An MP3 of some 8 megabytes (as in the browser runs that showed the start asked
    # again).
    seconds = 200
    found, _, _ = world.placeholder_track("chromium-again", [], seconds=seconds)
    row = world.server.call(
        lambda: world.services.store.fetchone(
            "SELECT isrc FROM placeholders WHERE song_id = ?", [found]
        )
    )
    assert row is not None
    audio = world.tmp / "chromium-again.mp3"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
         f"anoisesrc=d={seconds}:c=pink:a=0.3:r=44100", "-ac", "2", "-c:a", "libmp3lame",
         "-b:a", "320k", str(audio)],
        check=True,
    )  # fmt: skip
    a.add(
        FakeTrack(isrc=str(row["isrc"]), audio=audio, content_type="audio/mpeg", chunk_delay=0.005)
    )  # (~3 MB/s)

    def state() -> str:
        now = world.server.call(
            lambda: world.services.store.fetchone(
                "SELECT state FROM placeholders WHERE song_id = ?", [found]
            )
        )
        assert now is not None
        return str(now["state"])

    retention.enabled = True
    try:
        with collected("shijhon.access") as access, pw.sync_playwright() as p:
            browser = p.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
            try:
                page = browser.new_page()
                page.goto(f"{world.server.base_url}/rest/ping.view")
                page.evaluate(SET_ASIDE)
                page.evaluate(f"p2.src = {json.dumps(url(world, found))};")  # loaded ahead
                deadline = time.monotonic() + 60
                while state() != "delivered":  # read on to its end, and kept
                    assert time.monotonic() < deadline, "the song was not kept"
                    time.sleep(0.5)
                time.sleep(110)  # (set aside: suspended, its blocks let go)
                page.evaluate("p2.play();")
                time.sleep(6)
                events: list[Any] = page.evaluate("window.events")
                at = page.evaluate("p2.currentTime")
            finally:
                browser.close()
    finally:
        retention.enabled = False
    starts = [line for line in access if "rest stream" in line and "asked bytes=0-" in line]
    assert len(starts) >= 2, access  # the start loaded ahead, and asked again
    assert not [e for e in events if e[1] == "error"], (events, access)
    assert at > 3, (events, access)  # it plays


def test_a_dash_song_served_at_once_seeks_into_segments_not_fetched_yet(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """A DASH song served at once is a native FLAC with a seek table: its
    segments come slowly, and a seek into the tone of its later part, while only its first
    segments are there, asks for a range of that part, which waits for that segment alone
    (fetched before those in between) and decodes it - within a few seconds, as a seek
    into today's MP4 of the segments did by its index."""
    quiet, tone = 60, 40
    key = "chromium-dash-seek"
    found, _, _ = world.placeholder_track(key, [], seconds=quiet + tone)
    row = world.server.call(
        lambda: world.services.store.fetchone(
            "SELECT isrc FROM placeholders WHERE song_id = ?", [found]
        )
    )
    assert row is not None
    folder = world.tmp / key
    folder.mkdir()
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", f"anoisesrc=d={quiet}:c=pink:a=0.002:r=44100",
         "-f", "lavfi", "-i", f"sine=frequency=1000:sample_rate=44100:duration={tone}",
         "-filter_complex",
         "[0:a]aformat=channel_layouts=stereo[q];[1:a]aformat=channel_layouts=stereo[t];"
         "[q][t]concat=n=2:v=0:a=1",
         "-c:a", "flac", "-strict", "experimental", "-f", "dash", "-seg_duration", "4",
         "-use_template", "1", "-use_timeline", "1", "-adaptation_sets", "id=0,streams=a",
         str(folder / "out.mpd")],
        check=True,
    )  # fmt: skip
    a.add(
        FakeTrack(isrc=str(row["isrc"]), audio=folder / "out.mpd", dash=folder, segment_delay=0.8)
    )
    settings = world.services.deliverer.settings
    settings.dash_segments_at_once = 2  # (the fill is slow: a few segments a second)
    expected = world.dash_form(found, folder)
    total = len(expected)
    answers: list[tuple[str, int, dict[str, str]]] = []
    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
            try:
                page = browser.new_page()
                page.on(
                    "response",
                    lambda r: (
                        answers.append(
                            (r.request.headers.get("range", ""), r.status, dict(r.headers))
                        )
                        if "stream.view" in r.url
                        else None
                    ),
                )
                page.goto(f"{world.server.base_url}/rest/ping.view")
                page.evaluate(PAGE)
                page.evaluate(LISTEN)
                page.evaluate(f"el.src = {json.dumps(url(world, found))};")
                page.evaluate("el.play();")
                deadline = time.monotonic() + 10
                while page.evaluate("el.currentTime") < 0.3:
                    assert time.monotonic() < deadline, page.evaluate("window.events")
                    time.sleep(0.05)
                before = page.evaluate("level()")
                fetched = len([r for r in a.requests("segment") if not r["probe"]])
                asked_before = len(answers)
                target = quiet + tone * 0.5
                page.evaluate(f"el.currentTime = {target};")
                sought = time.monotonic()
                while page.evaluate("el.seeking || el.currentTime < %f" % (target + 0.25)):
                    assert time.monotonic() - sought < 8, page.evaluate("window.events")
                    time.sleep(0.04)
                resumed = time.monotonic() - sought
                time.sleep(1)
                after = page.evaluate("level()")
                events: list[Any] = page.evaluate("window.events")
            finally:
                browser.close()
    finally:
        settings.dash_segments_at_once = 4
    assert not [e for e in events if e[0] == "error"], events
    names = sorted(p.name for p in folder.glob("chunk-stream0-*.m4s"))
    assert fetched < len(names) // 2, fetched  # (the seek came long before the fill's end)
    assert before < 0.01  # (it had the quiet part)
    seeks = [
        (int(asked.removeprefix("bytes=").split("-")[0]), status, headers)
        for asked, status, headers in answers[asked_before:]
        if asked.startswith("bytes=") and asked.removeprefix("bytes=").split("-")[0].isdigit()
    ]
    landed = [found for found in seeks if found[0] > total * quiet / (quiet + tone)]
    assert landed, answers
    start, status, headers = landed[0]
    assert status == 206 and headers["content-range"].startswith(f"bytes {start}-")
    assert headers["content-range"].endswith(f"/{total}") and headers["etag"].startswith('"sf-')
    assert headers["content-type"] == "audio/flac"
    assert after > 0.05, (before, after)  # the tone: the bytes at the target, decoded
    # Its segment was fetched before those between the play and it (by the seek table:
    # one segment waited for), and the seek resumed within a few seconds.
    order = [r["name"] for r in a.requests("segment") if not r["probe"] and "init" not in r["name"]]
    wanted, between = names[int(target // 4)], names[int(quiet // 4) - 1]
    assert wanted in order, order
    assert between not in order or order.index(wanted) < order.index(between), order
    assert resumed < 4, resumed
    print(f"seek resumed after {resumed:.2f}s with {fetched} of {len(names)} segments there")

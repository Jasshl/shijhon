"""Suite K (continued) - an add-on's answer that breaks off before its end.

Navidrome's own server drops the connection when a source read fails in the middle of a
body, so an app never takes a cut-off song for the whole file. Shijhon does the same for
every answer whose length the app was not told (a chunked answer): the app gets the bytes
that came and then a broken connection, never a clean end. An answer that really ended
(its framing said so) ends cleanly. Answers of a told length end short of it, which the
app sees as an error too.
"""

from __future__ import annotations

import shutil
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest

from shijhon.delivery import retain
from shijhon.proxy.app import ProxyApp
from shijhon.proxy.auth import CredentialChecker
from shijhon.proxy.upstream import Upstream
from tests.conftest import NavidromeFactory
from tests.harness.audio_forms import audio_form
from tests.harness.dash_fixtures import FLAC as FLAC_ID
from tests.harness.dash_fixtures import dash_audio, segment_names
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.fake_addon import FakeAddon, FakeTrack
from tests.harness.hls_fixtures import hls_audio
from tests.harness.library import frequency_for
from tests.harness.running import running

SECONDS = 20
LONG = 20  # ten DASH segments


@pytest.fixture(scope="module")
def world(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[DeliveryWorld]:
    with delivery_world(
        navidrome_factory(), tmp_path_factory.mktemp("early-end"), warm_ahead_depth=0
    ) as w:
        yield w


@pytest.fixture
def a(world: DeliveryWorld) -> Iterator[FakeAddon]:
    world.clear_sources()
    addon = world.addon("A")
    world.add_source(addon)
    retention = world.services.deliverer.retention
    assert retention is not None
    yield addon
    world.clear_sources()
    retention.holding = True


def holding(world: DeliveryWorld, on: bool) -> None:
    retention = world.services.deliverer.retention
    assert retention is not None
    retention.holding = on


def as_it_is(world: DeliveryWorld, a: FakeAddon, key: str) -> tuple[str, FakeTrack, bytes]:
    """A placeholder whose add-on has a WAV file (served as the add-on sends it)."""
    song, fakes, _ = world.placeholder_track(key, [a], seconds=SECONDS)
    audio = world.tmp / f"{key}.wav"
    shutil.copyfile(audio_form("wav", frequency_for(key), SECONDS), audio)
    fakes[a].audio, fakes[a].content_type = audio, "audio/wav"
    return song, fakes[a], audio.read_bytes()


def received(world: DeliveryWorld, song: str) -> tuple[bytes, Exception | None, httpx.Headers]:
    """What the app gets of the whole song: its bytes, and how the answer ended (None: a
    clean end)."""
    got = b""
    answer = world.client().request("stream", {"id": song}, stream=True)
    try:
        for chunk in answer.iter_raw():
            got += chunk
    except httpx.HTTPError as exc:
        return got, exc, answer.headers
    finally:
        answer.close()
    return got, None, answer.headers


@pytest.fixture
def read_on(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Each answer read on to its end while its app keeps its connection (``_ReadOn``)."""
    seen: list[bool] = []
    reading = retain._ReadOn.read

    async def read(self: retain._ReadOn, *args: Any) -> None:
        seen.append(True)
        await reading(self, *args)

    monkeypatch.setattr(retain._ReadOn, "read", read)
    return seen


@pytest.mark.parametrize("held", [False, True], ids=["passed-on", "read-on"])
def test_a_plain_answer_of_untold_size_that_breaks_off_is_no_clean_end(
    world: DeliveryWorld, a: FakeAddon, held: bool, read_on: list[bool]
) -> None:
    holding(world, held)
    song, fake, data = as_it_is(world, a, f"early-plain-{held}")
    fake.untold_size, fake.ranges = True, False
    fake.break_after = len(data) // 3
    got, ended, headers = received(world, song)
    assert "content-length" not in headers
    assert got == data[: len(got)] and len(got) <= len(data) // 3
    assert isinstance(ended, httpx.RemoteProtocolError), ended
    assert bool(read_on) == held


@pytest.mark.parametrize("held", [False, True], ids=["passed-on", "read-on"])
def test_a_final_form_answer_of_untold_size_that_breaks_off_is_no_clean_end(
    world: DeliveryWorld, a: FakeAddon, held: bool, read_on: list[bool]
) -> None:
    holding(world, held)
    song, fakes, audio = world.placeholder_track(f"early-final-{held}", [a], seconds=SECONDS)
    fakes[a].untold_size, fakes[a].ranges = True, False
    data = world.final_form(song, audio)
    fakes[a].break_after = len(data) // 3
    got, ended, headers = received(world, song)
    assert "content-length" not in headers
    assert got == data[: len(got)] and len(got) < len(data)
    assert isinstance(ended, httpx.RemoteProtocolError), ended
    assert bool(read_on) == held


@pytest.mark.parametrize("held", [False, True], ids=["passed-on", "read-on"])
def test_an_answer_of_untold_size_that_ended_is_a_clean_end(
    world: DeliveryWorld, a: FakeAddon, held: bool
) -> None:
    holding(world, held)
    song, fakes, audio = world.placeholder_track(f"early-whole-{held}", [a], seconds=SECONDS)
    fakes[a].untold_size, fakes[a].ranges = True, False
    data = world.final_form(song, audio)
    got, ended, _ = received(world, song)
    assert ended is None and got == data
    plain, fake, raw = as_it_is(world, a, f"early-whole-plain-{held}")
    fake.untold_size, fake.ranges = True, False
    got, ended, _ = received(world, plain)
    assert ended is None and got == raw


def _isrc(world: DeliveryWorld, song: str) -> str:
    row = world.server.call(
        lambda: world.services.store.fetchone(
            "SELECT isrc FROM placeholders WHERE song_id = ?", [song]
        )
    )
    assert row is not None
    return str(row["isrc"])


def test_a_dash_song_served_at_once_whose_segment_breaks_off_is_no_clean_end(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """A DASH song is served from its first segments on, with its size told: a later
    segment whose answers break off every time ends the app's answer short of that size,
    with a broken connection."""
    song, _, _ = world.placeholder_track("early-dash", [], seconds=LONG)
    folder = dash_audio("early-dash", LONG)
    names = segment_names(folder, FLAC_ID)
    a.add(FakeTrack(isrc=_isrc(world, song), audio=folder / "out.mpd", dash=folder,
                    segment_faults={names[-1]: [0] * 50}))  # fmt: skip
    got, ended, headers = received(world, song)
    assert headers.get("content-length") and len(got) < int(headers["content-length"])
    assert isinstance(ended, httpx.RemoteProtocolError), ended


def test_an_hls_song_whose_segment_breaks_off_is_refused_before_its_headers(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """An HLS song is joined before it is sent: a segment whose answers break off every
    time leaves the song without audio, told before any header of audio."""
    song, _, _ = world.placeholder_track("early-hls", [], seconds=SECONDS)
    folder = hls_audio("early-hls", SECONDS)
    a.add(FakeTrack(isrc=_isrc(world, song), audio=folder / "out.m3u8", hls=folder,
                    segment_faults={"seg_1.m4s": [0] * 50}))  # fmt: skip
    _, ended, headers = received(world, song)
    assert ended is None
    assert not headers.get("content-type", "").startswith("audio/"), headers


@pytest.mark.parametrize("breaks", [True, False], ids=["broken", "whole"])
def test_navidrome_s_answer_that_breaks_off_is_passed_on_as_a_broken_connection(
    breaks: bool,
) -> None:
    """Navidrome's own answer forwarded as it comes (a conversion of untold size): when it
    breaks off, the app's connection is dropped after what came; when it ends, it ends."""

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"audio" * 1000
            if breaks:
                raise httpx.RemoteProtocolError("Navidrome's answer broke off")
            yield b"more"

    upstream = Upstream("http://navidrome.test")

    async def answered(*_: Any) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "audio/mpeg"}, stream=Stream())

    upstream.send = answered  # type: ignore[method-assign]
    proxy = ProxyApp(upstream, CredentialChecker(upstream))

    async def app(scope: Any, receive: Any, send: Any) -> None:
        await proxy._send_upstream("GET", b"/rest/stream", b"", [], None, receive, send)

    with running(app, lifespan="off") as server:
        got = b""
        ended: Exception | None = None
        with httpx.Client() as client, client.stream("GET", server.base_url) as answer:
            assert "content-length" not in answer.headers
            try:
                for chunk in answer.iter_raw():
                    got += chunk
            except httpx.HTTPError as exc:
                ended = exc
    assert got.startswith(b"audio" * 1000)
    if breaks:
        assert isinstance(ended, httpx.RemoteProtocolError) and got == b"audio" * 1000
    else:
        assert ended is None and got == b"audio" * 1000 + b"more"

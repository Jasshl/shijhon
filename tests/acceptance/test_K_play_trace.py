"""Suite K (continued) - a play followed past its first byte, for Diagnostics' Recent
starts: how its first answer ended, and each later request (a seek, a resume, its start
asked again) with the range asked for, where its answer came from (the add-on's link, a
new link, the copy Shijhon holds, Navidrome), its time to first byte and how it ended - what
the server sent, kept in memory only.
"""

from __future__ import annotations

import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from shijhon.delivery.traces import PlayTrace, Routing
from shijhon.proxy.upstream import CLIENT_LEFT, SENT_WHOLE
from tests.conftest import NavidromeFactory
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.fake_addon import FakeAddon, FakeTrack

CLIENT = "trace-player"


@pytest.fixture(scope="module")
def world(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[DeliveryWorld]:
    with delivery_world(
        navidrome_factory(), tmp_path_factory.mktemp("trace"), warm_ahead_depth=0
    ) as w:
        yield w


@pytest.fixture
def a(world: DeliveryWorld) -> Iterator[FakeAddon]:
    world.clear_sources()
    addon = world.addon("A")
    world.add_source(addon)
    retention = world.services.deliverer.retention
    assert retention is not None
    holding = retention.holding
    yield addon
    world.clear_sources()
    retention.holding = holding
    world.services.deliverer.settings.pin_ttl_seconds = 1800.0


def noise(world: DeliveryWorld, key: str, seconds: int = 60) -> Path:
    """Pink noise: a FLAC of several megabytes, more than a connection buffers."""
    path = world.tmp / f"{key}.flac"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
         f"anoisesrc=d={seconds}:c=pink:a=0.3:r=44100:seed=3", "-ac", "2", "-c:a", "flac",
         str(path)],
        check=True,
    )  # fmt: skip
    return path


def song(world: DeliveryWorld, a: FakeAddon, key: str, **track: Any) -> tuple[str, bytes]:
    """A placeholder whose audio is long noise at ``a``: its ID and its file as served."""
    found, _, _ = world.placeholder_track(key, [], seconds=60)
    row = world.server.call(
        lambda: world.services.store.fetchone(
            "SELECT isrc FROM placeholders WHERE song_id = ?", [found]
        )
    )
    assert row is not None
    fake = a.add(FakeTrack(isrc=str(row["isrc"]), audio=noise(world, key), **track))
    return found, world.final_form(found, fake.audio)


def stream(
    world: DeliveryWorld, song_id: str, wanted: str | None = None, **more: str
) -> httpx.Response:
    headers = {**({"range": wanted} if wanted else {}), **more}
    return world.client(client=CLIENT).request("stream", {"id": song_id}, headers=headers)


def wait_for(done: Any, seconds: float = 20.0) -> None:
    deadline = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < deadline, "not in time"
        time.sleep(0.05)


def started(world: DeliveryWorld, title: str) -> Routing:
    """The newest start of the song in Recent starts."""
    found = [r for r in world.services.deliverer.recent if r.title == title]
    assert found, "no start of it"
    return found[-1]


def held(world: DeliveryWorld, song_id: str) -> list[tuple[int, int]]:
    """What Shijhon holds of the song's file at the add-ons."""
    retention = world.services.deliverer.retention
    assert retention is not None
    rows = [e for e in retention._entries.values() if e.track.song_id == song_id]
    return list(rows[0].covered) if rows else []


def title_of(world: DeliveryWorld, song_id: str) -> str:
    row = world.server.call(
        lambda: world.services.store.fetchone(
            "SELECT title FROM placeholders WHERE song_id = ?", [song_id]
        )
    )
    assert row is not None
    return str(row["title"])


def test_a_play_s_seeks_and_resume_are_followed(world: DeliveryWorld, a: FakeAddon) -> None:
    """Its first answer sent to its end; a seek after the link expired: a new link from the
    add-on; a seek on that link; one the client leaves; and the resume from where it
    left - each with its range, its add-on, its time to first byte and its bytes."""
    retention = world.services.deliverer.retention
    assert retention is not None
    retention.holding = False  # (the add-on's links: the held copy has its own test)
    song_id, data = song(world, a, "trace-links", expire_after=1, expire_status=410)
    assert stream(world, song_id).content == data
    play = started(world, title_of(world, song_id)).play
    assert isinstance(play, PlayTrace) and len(play.id) == 8
    wait_for(lambda: play.ending == SENT_WHOLE)
    assert play.sent == len(data) and play.final and play.next == len(data)

    first = stream(world, song_id, "bytes=1000-")
    assert first.status_code == 206 and first.content == data[1000:]
    second = stream(world, song_id, "bytes=2000-2999")
    assert second.status_code == 206 and second.content == data[2000:3000]
    wait_for(lambda: len(play.later) == 2 and all(r.ending for r in play.later))
    renewed, pinned = play.later
    assert (renewed.what, renewed.answered) == ("seek", "renewed")
    assert (renewed.ranged, renewed.first, renewed.last) == ("bytes", 1000, None)
    assert renewed.source == "A" and renewed.status == 206 and renewed.final
    assert renewed.sent == len(data) - 1000 and renewed.ending == SENT_WHOLE
    assert renewed.seconds is not None and 0 < renewed.seconds < 10
    assert (pinned.what, pinned.answered, pinned.sent) == ("seek", "link", 1000)

    # A client that leaves early, then asks for the rest from where its bytes stopped.
    left = world.client(client=CLIENT).request(
        "stream", {"id": song_id}, headers={"range": "bytes=4000-"}, stream=True
    )
    next(left.iter_raw(16384))
    left.close()
    wait_for(lambda: len(play.later) == 3 and play.later[-1].ending != "")
    gone = play.later[-1]
    assert gone.ending == CLIENT_LEFT and gone.sent is not None
    assert 0 < gone.sent < len(data) - 4000
    assert play.next == 4000 + gone.sent
    resumed = stream(world, song_id, f"bytes={play.next}-")
    assert resumed.status_code == 206
    wait_for(lambda: len(play.later) == 4 and play.later[-1].ending != "")
    # (Its link answers once: the resume may need a new one too.)
    assert play.later[-1].what == "resume" and play.later[-1].answered in ("link", "renewed")


def test_a_seek_from_the_held_copy_and_one_without_audio(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """A seek the copy Shijhon holds answers names no add-on; a seek that gets no audio
    (the link expired, the add-on gives no other) says why."""
    retention = world.services.deliverer.retention
    assert retention is not None
    retention.holding = True
    song_id, data = song(world, a, "trace-held")
    assert stream(world, song_id).content == data
    play = started(world, title_of(world, song_id)).play
    assert play is not None
    wait_for(lambda: play.ending == SENT_WHOLE)
    wait_for(lambda: held(world, song_id) == [(0, len(data))])
    middle = len(data) // 2
    seek = stream(world, song_id, f"bytes={middle}-")
    assert seek.status_code == 206 and seek.content == data[middle:]
    wait_for(lambda: len(play.later) == 1 and play.later[0].ending != "")
    copy = play.later[0]
    assert (copy.answered, copy.source, copy.ending) == ("held", "", SENT_WHOLE)
    assert copy.final  # (the held copy is the file in final form, as it was served)

    retention.holding = False
    world.services.deliverer.settings.pin_ttl_seconds = 0.0  # expired
    for fake in a.tracks.values():
        fake.stream_status = 503  # and no new link
    lost = stream(world, song_id, "bytes=5000-")
    assert lost.headers["content-type"].startswith(("application/json", "text/"))
    wait_for(lambda: len(play.later) == 2)
    missed = play.later[1]
    assert missed.answered == "" and missed.failed and missed.sent is None


def test_the_trace_stays_bounded(world: DeliveryWorld, a: FakeAddon) -> None:
    """A play keeps its newest later requests, and counts those no longer kept."""
    retention = world.services.deliverer.retention
    assert retention is not None
    retention.holding = False
    song_id, data = song(world, a, "trace-many")
    assert stream(world, song_id).content == data
    play = started(world, title_of(world, song_id)).play
    assert play is not None
    asked = play.later.maxlen
    assert asked is not None
    for n in range(asked + 3):
        assert stream(world, song_id, f"bytes={100 + n}-{100 + n}").status_code == 206
    wait_for(lambda: play.more == 3)
    last = 100 + asked + 2
    assert len(play.later) == asked and (play.later[-1].first, play.later[-1].last) == (last, last)


def test_a_seek_whose_if_range_names_another_file_stays_on_its_play(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """A later request whose ``If-Range`` names another file gets the whole file (a 200,
    opened anew inside Shijhon): it is that play's later request, not a new start."""
    retention = world.services.deliverer.retention
    assert retention is not None
    retention.holding = False
    song_id, data = song(world, a, "trace-if-range")
    assert stream(world, song_id).content == data
    play = started(world, title_of(world, song_id)).play
    assert play is not None
    whole = stream(world, song_id, "bytes=1000-", **{"if-range": '"another-file"'})
    assert whole.status_code == 200 and whole.content == data
    wait_for(lambda: len(play.later) == 1 and play.later[0].ending != "")
    later = play.later[0]
    assert (later.what, later.status, later.answered) == ("seek", 200, "link")
    assert later.sent == len(data) and later.ending == SENT_WHOLE


def test_a_condition_only_answer_sends_no_audio(world: DeliveryWorld, a: FakeAddon) -> None:
    """A later request the play's file answers by its conditions alone (304) sends no
    audio: no time to a first byte, and the add-on's link it was told by."""
    retention = world.services.deliverer.retention
    assert retention is not None
    retention.holding = False
    song_id, data = song(world, a, "trace-304")
    first = stream(world, song_id)
    assert first.content == data
    play = started(world, title_of(world, song_id)).play
    assert play is not None
    same = stream(world, song_id, "bytes=1000-", **{"if-none-match": first.headers["etag"]})
    assert same.status_code == 304
    wait_for(lambda: len(play.later) == 1 and play.later[0].ending != "")
    later = play.later[0]
    assert (later.status, later.seconds, later.sent, later.answered) == (304, None, 0, "link")

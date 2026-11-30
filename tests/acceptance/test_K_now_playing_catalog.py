"""Suite K (continued) - "now playing" for a catalog song played from the search, as a real
app did it (a NaviBeat check, 2026-11-27): it reports the song as playing under one client
name ("NaviBeat Mac": its "now playing" report commits the song, and Navidrome names the
entry's player after it) and streams it under another ("NaviBeat"). The entry still shows
the play's real format; another account's, another address's and an app that reports under
its own stream name stay as they are (``Interceptor.note_report``)."""

from __future__ import annotations

import copy
import itertools
import shutil
import time
from collections.abc import Iterator
from typing import Any

import pytest

from tests.conftest import NavidromeFactory
from tests.harness.audio_forms import audio_form
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.fake_addon import FakeAddon, FakeTrack
from tests.harness.replay import Replay, fixture
from tests.harness.subsonic import SubsonicClient

TEMPLATE = "album-duo-deluxe-clean"
_COPIES = itertools.count(1)
STREAMS, REPORTS = "NaviBeat", "NaviBeat Mac"


@pytest.fixture(scope="module")
def replay() -> Replay:
    return Replay()


@pytest.fixture(scope="module")
def world(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory, replay: Replay
) -> Iterator[DeliveryWorld]:
    with delivery_world(
        navidrome_factory(),
        tmp_path_factory.mktemp("now-catalog"),
        catalog=replay.catalog(),
        warm_ahead_depth=0,  # (reports are noted for "now playing" all the same)
    ) as w:
        w.add_source(w.addon("Source"))
        yield w


@pytest.fixture
def addon(world: DeliveryWorld) -> FakeAddon:
    addon = world.addons[0]
    addon.clear()
    return addon


def catalog_song(world: DeliveryWorld, replay: Replay, addon: FakeAddon) -> str:
    """A catalog song (of a new copy of the template album) whose add-on audio is an MP3."""
    number = next(_COPIES)
    body = copy.deepcopy(fixture(TEMPLATE)["body"])
    album = f"8{number:03d}00355"
    body["ref"]["id"] = album
    body["title"] = f"{body['title']} now {number}"
    audio = world.tmp / f"now-catalog-{number}.mp3"
    shutil.copyfile(audio_form("mp3_id3", 500 + 20 * number, 8), audio)
    for index, raw in enumerate(body["tracks"]):
        raw["ref"]["id"] = f"8{number:03d}{index:05d}"
        raw["album"]["id"] = album
        raw["album_title"] = body["title"]
        raw["isrc"] = f"ZZNPC{number:03d}{index:04d}"
        addon.add(FakeTrack(isrc=raw["isrc"], audio=audio, content_type="audio/mpeg"))
    replay.by_path[f"albums/{album}"] = {"path": f"albums/{album}", "status": 200, "body": body}
    return f"sh.tr.demo.{body['tracks'][0]['ref']['id']}"


def app(world: DeliveryWorld, name: str, **kwargs: Any) -> SubsonicClient:
    return world.client(client=name, **kwargs)


def entry(world: DeliveryWorld, song: str, player: str, *, direct: bool = False) -> dict[str, Any]:
    """The song's "now playing" entry of that player (``direct``: Navidrome's own)."""
    client = world.nd.client() if direct else app(world, STREAMS)
    deadline = time.monotonic() + 10
    while True:
        entries = client.ok("getNowPlaying").get("nowPlaying", {}).get("entry", [])
        found = [e for e in entries if e["id"] == song and e["playerName"] == player]
        if found:
            return {k: v for k, v in found[0].items() if k not in ("positionMs", "minutesAgo")}
        assert time.monotonic() < deadline, "not listed as playing"
        time.sleep(0.1)


def native(world: DeliveryWorld, catalog_id: str) -> str:
    answer = str(app(world, STREAMS).ok("getSong", {"id": catalog_id})["song"]["id"])
    assert not answer.startswith("sh.")
    return answer


@pytest.mark.parametrize("report_first", [True, False], ids=["report-first", "stream-first"])
def test_a_catalog_song_reported_under_another_client_name_shows_its_real_format(
    world: DeliveryWorld, replay: Replay, addon: FakeAddon, report_first: bool
) -> None:
    song = catalog_song(world, replay, addon)

    def report() -> None:
        app(world, REPORTS).ok("scrobble", {"id": song, "submission": "false"})

    if report_first:
        report()  # (it commits the song: a placeholder now)
    answer = app(world, STREAMS).request("stream", {"id": song})
    assert answer.status_code == 200 and answer.headers["content-type"] == "audio/mpeg"
    if not report_first:
        report()
    played = native(world, song)
    shown = entry(world, played, REPORTS)
    assert (shown["suffix"], shown["contentType"]) == ("mp3", "audio/mpeg")
    assert shown["bitRate"] > 0
    theirs = entry(world, played, REPORTS, direct=True)
    assert theirs["suffix"] == "flac"  # (Navidrome's own: the placeholder's silent file)


def test_other_reports_of_the_song_stay_navidrome_s(
    world: DeliveryWorld, replay: Replay, addon: FakeAddon
) -> None:
    """The song streamed under one client name: another account reporting it under a new
    client name, and an app that also reports under its stream name (then its other report
    name is another player), keep Navidrome's values."""
    song = catalog_song(world, replay, addon)
    app(world, STREAMS).ok("scrobble", {"id": song, "submission": "false"})
    assert app(world, STREAMS).request("stream", {"id": song}).status_code == 200
    played = native(world, song)
    other = ("other-account", "invented-password-o")
    world.nd.create_user(*other)
    SubsonicClient(world.server.base_url, *other, client=REPORTS).ok(
        "scrobble", {"id": played, "submission": "false"}
    )
    app(world, "Another Player").ok("scrobble", {"id": played, "submission": "false"})
    assert entry(world, played, STREAMS)["suffix"] == "mp3"  # (its own report: exact)
    for player, user in ((REPORTS, other[0]), ("Another Player", None)):
        client = world.nd.client()
        deadline = time.monotonic() + 10
        while True:
            entries = app(world, STREAMS).ok("getNowPlaying")["nowPlaying"].get("entry", [])
            mine = [
                e for e in entries
                if e["id"] == played and e["playerName"] == player
                and (user is None or e["username"] == user)
            ]  # fmt: skip
            if mine:
                break
            assert time.monotonic() < deadline, "not listed"
            time.sleep(0.1)
        assert mine[0]["suffix"] == "flac"
        assert client.ok("getNowPlaying") is not None

"""Suite K (continued) - the real format of a play from the add-ons in ``getNowPlaying``
(``views/now_playing.py``): while a listener's play of a placeholder comes from an add-on,
its entry carries the format, type and bitrate of the audio sent; listings keep the
placeholder's own; Navidrome's entry again once that play is over. An owned song's entry
stays Navidrome's (``test_K_quality.py`` has the one played from the add-ons below the
listener's minimum)."""

from __future__ import annotations

import contextlib
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from tests.conftest import NavidromeFactory
from tests.harness import xsd
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.fake_addon import FakeAddon, FakeTrack
from tests.harness.subsonic import SubsonicClient

CLIENT = "now-player"


@pytest.fixture(scope="module")
def world(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[DeliveryWorld]:
    with delivery_world(
        navidrome_factory(), tmp_path_factory.mktemp("now"), warm_ahead_depth=0
    ) as w:
        yield w


@pytest.fixture
def a(world: DeliveryWorld) -> Iterator[FakeAddon]:
    world.clear_sources()
    addon = world.addon("A")
    world.add_source(addon)
    yield addon
    world.clear_sources()


def entry_of(world: DeliveryWorld, song: str, *, direct: bool = False) -> dict[str, Any]:
    """The song's ``getNowPlaying`` entry (``direct``: as Navidrome itself answers)."""
    client = world.nd.client() if direct else world.client(client=CLIENT)
    deadline = time.monotonic() + 10
    while True:
        entries = client.ok("getNowPlaying").get("nowPlaying", {}).get("entry", [])
        found = [e for e in entries if e["id"] == song]
        if found:
            return found[0]  # type: ignore[no-any-return]
        assert time.monotonic() < deadline, "not listed as playing"
        time.sleep(0.1)


# What changes between two reads of the same entry.
MOVING = ("positionMs", "minutesAgo")
FORMAT = ("suffix", "contentType", "bitRate")


def steady(entry: dict[str, Any], *leave: str) -> dict[str, Any]:
    """The entry without what changes between two reads (and without ``leave``)."""
    return {k: v for k, v in entry.items() if k not in (*MOVING, *leave)}


def playing(world: DeliveryWorld, song: str) -> None:
    """The app's "now playing" report for the song."""
    world.client(client=CLIENT).ok("scrobble", {"id": song, "submission": "false"})


def test_a_placeholder_playing_from_an_add_on_shows_its_real_format(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    song, _, _ = world.placeholder_track("now-mp3", [a], fmt="mp3", content_type="audio/mpeg")
    listed = world.client(client=CLIENT).ok("getSong", {"id": song})["song"]
    assert listed["suffix"] == "flac"  # (the placeholder's own file, in listings)
    answer = world.client(client=CLIENT).request("stream", {"id": song})
    assert answer.status_code == 200 and answer.headers["content-type"] == "audio/mpeg"
    playing(world, song)
    entry = entry_of(world, song)
    assert (entry["suffix"], entry["contentType"]) == ("mp3", "audio/mpeg")
    assert entry["bitRate"] > 0
    theirs = entry_of(world, song, direct=True)
    assert theirs["suffix"] == "flac"  # (Navidrome's own entry: the silent file)
    # Everything else in the entry is Navidrome's.
    assert steady(entry, *FORMAT) == steady(theirs, *FORMAT)
    # XML says the same.
    body = world.client(client=CLIENT).request("getNowPlaying", fmt="xml").content
    assert xsd.valid(body)
    assert xsd.valid(world.nd.client().request("getNowPlaying", fmt="xml").content)
    root = ET.fromstring(body)  # noqa: S314
    found = [e for e in root.iter() if e.tag.endswith("entry") and e.get("id") == song]
    assert found and found[0].get("suffix") == "mp3"
    assert found[0].get("contentType") == "audio/mpeg"
    assert found[0].get("bitRate") == str(entry["bitRate"])
    # Listings keep the placeholder's own description meanwhile.
    assert world.client(client=CLIENT).ok("getSong", {"id": song})["song"] == listed


def test_the_entry_follows_the_play_and_is_navidrome_s_once_the_song_is_kept(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """The listener's next play of the song comes from another add-on in another format:
    the entry follows it. Once the song's audio is kept in the library, its entry is
    Navidrome's own."""
    song, fakes, _ = world.placeholder_track("now-next", [a], fmt="mp3", content_type="audio/mpeg")
    b = world.addon("B")
    world.add_source(b)
    b.add(FakeTrack(isrc=fakes[a].isrc, audio=world.audio("now-next-b", "flac", 3)))
    assert world.client(client=CLIENT).request("stream", {"id": song}).status_code == 200
    playing(world, song)
    assert entry_of(world, song)["suffix"] == "mp3"
    settings = world.services.deliverer.settings
    settings.pin_ttl_seconds = 0.0  # (its link expired)
    fakes[a].stream_status = 503  # (and A has nothing now: B plays it)
    retention = world.services.deliverer.retention
    assert retention is not None
    try:
        retention.enabled = True  # (songs streamed are kept)
        again = world.client(client=CLIENT).request("stream", {"id": song})
        assert again.status_code == 200 and again.headers["content-type"] == "audio/flac"
        assert b.requests("audio")
        playing(world, song)
        deadline = time.monotonic() + 20
        while state(world, song) != "delivered":
            # (Until the song is kept: the play from B, in FLAC.)
            if state(world, song) == "placeholder":
                entry = entry_of(world, song)
                assert (entry["suffix"], entry["contentType"]) in (
                    ("flac", "audio/flac"), (entry_of(world, song, direct=True)["suffix"],
                                             entry_of(world, song, direct=True)["contentType"]),
                )  # fmt: skip
            assert time.monotonic() < deadline, "not kept in time"
            time.sleep(0.1)
        playing(world, song)
        assert steady(entry_of(world, song)) == steady(entry_of(world, song, direct=True))
    finally:
        retention.enabled = False
        settings.pin_ttl_seconds = 1800.0


def state(world: DeliveryWorld, song: str) -> str:
    row = world.server.call(
        lambda: world.services.store.fetchone(
            "SELECT state FROM placeholders WHERE song_id = ?", [song]
        )
    )
    assert row is not None
    return str(row["state"])


def test_the_plain_answer_comes_back_once_no_play_qualifies(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """No play from the add-ons known: Navidrome's answer, untouched. A song that played
    from an add-on and was then kept no longer counts: the answer is Navidrome's own again,
    passed on as it is."""
    with delivery_world(
        navidrome_factory(), tmp_path_factory.mktemp("now-plain"), warm_ahead_depth=0
    ) as fresh:
        interceptor = fresh.services.interceptor

        def same() -> None:
            ours = fresh.client(client=CLIENT).request("getNowPlaying")
            theirs = fresh.nd.client().request("getNowPlaying")
            assert ours.status_code == theirs.status_code == 200
            mine, navidromes = (
                [steady(e) for e in r.json()["subsonic-response"]["nowPlaying"].get("entry", [])]
                for r in (ours, theirs)
            )
            assert mine == navidromes

        assert not interceptor.hearing()
        same()
        addon = fresh.addon("A")
        fresh.add_source(addon)
        song, _, _ = fresh.placeholder_track("now-plain", [addon], fmt="mp3")
        retention = fresh.services.deliverer.retention
        assert retention is not None
        retention.enabled = True  # (songs streamed are kept)
        assert fresh.client(client=CLIENT).request("stream", {"id": song}).status_code == 200
        assert interceptor.hearing()
        deadline = time.monotonic() + 20
        while state(fresh, song) != "delivered":
            assert time.monotonic() < deadline, "not kept in time"
            time.sleep(0.1)
        playing(fresh, song)
        same()  # (the song is Navidrome's: what its play sent is forgotten)
        assert not interceptor.hearing()


def entry_for(
    world: DeliveryWorld, song: str, user: str, player: str, *, direct: bool = False
) -> dict[str, Any]:
    """The song's ``getNowPlaying`` entry of that account and player."""
    client = world.nd.client() if direct else world.client(client=CLIENT)
    deadline = time.monotonic() + 10
    while True:
        entries = client.ok("getNowPlaying").get("nowPlaying", {}).get("entry", [])
        found = [
            e for e in entries
            if (e["id"], e["username"], e["playerName"]) == (song, user, player)
        ]  # fmt: skip
        if found:
            return found[0]  # type: ignore[no-any-return]
        assert time.monotonic() < deadline, "not listed as playing"
        time.sleep(0.1)


def test_a_format_is_shown_only_on_the_entry_of_the_account_and_player_that_heard_it(
    world: DeliveryWorld, a: FakeAddon
) -> None:
    """Two accounts whose names differ only in letter case, both on the same player name,
    and a second player of the first account, all report the same song as playing; only
    one of them streamed it (an MP3): only that entry shows MP3, in JSON and XML."""
    song, _, _ = world.placeholder_track("now-who", [a], fmt="mp3", content_type="audio/mpeg")
    upper, lower = ("Æther", "invented-password-1"), ("æther", "invented-password-2")
    for name, password in (upper, lower):
        world.nd.create_user(name, password)
    heard = SubsonicClient(world.server.base_url, *upper, client=CLIENT)
    assert heard.request("stream", {"id": song}).headers["content-type"] == "audio/mpeg"
    for user, player in ((upper, CLIENT), (lower, CLIENT), (upper, "second-player")):
        SubsonicClient(world.server.base_url, *user, client=player).ok(
            "scrobble", {"id": song, "submission": "false"}
        )
    assert entry_for(world, song, upper[0], CLIENT)["suffix"] == "mp3"
    for user, player in ((lower[0], CLIENT), (upper[0], "second-player")):
        ours = entry_for(world, song, user, player)
        assert steady(ours) == steady(entry_for(world, song, user, player, direct=True))
        assert ours["suffix"] == "flac"
    body = world.client(client=CLIENT).request("getNowPlaying", fmt="xml").content
    root = ET.fromstring(body)  # noqa: S314
    shown = {
        (e.get("username"), e.get("playerName")): e.get("suffix")
        for e in root.iter()
        if e.tag.endswith("entry") and e.get("id") == song
    }
    assert shown == {
        (upper[0], CLIENT): "mp3", (lower[0], CLIENT): "flac", (upper[0], "second-player"): "flac"
    }  # fmt: skip


def test_a_second_player_s_own_play_is_its_own(world: DeliveryWorld, a: FakeAddon) -> None:
    """The first player stopped; a second player of the same account plays the song from
    another add-on, in another format: its entry shows that play's format."""
    song, fakes, _ = world.placeholder_track("now-two", [a], fmt="mp3", content_type="audio/mpeg")
    assert world.client(client=CLIENT).request("stream", {"id": song}).status_code == 200
    playing(world, song)
    assert entry_for(world, song, "admin", CLIENT)["suffix"] == "mp3"
    b = world.addon("B2")
    world.add_source(b)
    b.add(FakeTrack(isrc=fakes[a].isrc, audio=world.audio("now-two-b", "flac", 3)))
    fakes[a].stream_status = 503
    world.services.deliverer.settings.pin_ttl_seconds = 0.0
    try:
        second = world.client(client="second-player")
        assert second.request("stream", {"id": song}).headers["content-type"] == "audio/flac"
        second.ok("scrobble", {"id": song, "submission": "false"})
        entry = entry_for(world, song, "admin", "second-player")
        assert (entry["suffix"], entry["contentType"]) == ("flac", "audio/flac")
    finally:
        world.services.deliverer.settings.pin_ttl_seconds = 1800.0


def test_a_play_that_sent_nothing_shows_nothing(world: DeliveryWorld, a: FakeAddon) -> None:
    """A start the client left before any audio went out: no format is shown."""
    song, _, _ = world.placeholder_track(
        "now-left", [a], fmt="mp3", content_type="audio/mpeg", first_byte_delay=1.0
    )
    with contextlib.suppress(httpx.TimeoutException):  # (it leaves before any audio)
        world.client(client=CLIENT, timeout=0.3).request("stream", {"id": song})
    time.sleep(1.5)
    playing(world, song)
    assert steady(entry_of(world, song)) == steady(entry_of(world, song, direct=True))

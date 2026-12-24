"""Suite C (continued) — a catalog song played before its album is committed is served in
the form its library file will have: the tags its placeholder will carry, computed when
the play begins from the same catalog data and with the same function the commit writes
them with. Its seeks before and after the commit get bytes of one file, and with streamed
songs kept the library gets exactly the bytes served.

Catalog data comes from the demo records, with an album copied under new IDs for each
test (so that each begins before its album is in the library); audio from a fake add-on
that has the copies' ISRCs, in the layouts the final form writes.
"""

from __future__ import annotations

import copy
import itertools
import shutil
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import mutagen
import pytest

from shijhon.delivery import retain
from shijhon.placeholders import tags as tagging
from tests.conftest import NavidromeFactory
from tests.harness.audio_forms import audio_form
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.fake_addon import FakeAddon, FakeTrack
from tests.harness.hls_fixtures import hls_audio
from tests.harness.replay import Replay, fixture
from tests.harness.subsonic import SubsonicClient

TEMPLATE = "album-duo-deluxe-clean"  # 16 tracks
_COPIES = itertools.count(1)


@pytest.fixture(scope="module")
def replay() -> Replay:
    return Replay()


@pytest.fixture(scope="module")
def world(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory, replay: Replay
) -> Iterator[DeliveryWorld]:
    with delivery_world(
        navidrome_factory(),
        tmp_path_factory.mktemp("catalog-final"),
        catalog=replay.catalog(),
        keep_streamed_audio=True,
        warm_ahead_depth=0,
    ) as w:
        w.add_source(w.addon("Source"))
        yield w


@pytest.fixture
def addon(world: DeliveryWorld) -> FakeAddon:
    addon = world.addons[0]
    addon.clear()
    return addon


@pytest.fixture
def client(world: DeliveryWorld) -> Iterator[SubsonicClient]:
    c = world.client()
    yield c
    c.close()


def album_copy(
    world: DeliveryWorld, replay: Replay, addon: FakeAddon, form: str, **track: Any
) -> tuple[list[str], Path]:
    # (``track``: more of each fake track - ``hls``: its link an HLS playlist instead.)
    """A copy of the template album under new IDs (and ISRCs), whose add-on audio is a tone
    in the layout ``form``: the catalog IDs of its songs, and that audio."""
    number = next(_COPIES)
    body = copy.deepcopy(fixture(TEMPLATE)["body"])
    album = f"9{number:03d}00355"
    body["ref"]["id"] = album
    body["title"] = f"{body['title']} {number}"
    source = audio_form(form, 400 + 20 * number, 8)
    audio = world.tmp / f"catalog-final-{number}{source.suffix}"
    shutil.copyfile(source, audio)
    kinds = {".mp3": "audio/mpeg", ".flac": "audio/flac", ".m4a": "audio/mp4"}
    songs = []
    for index, raw in enumerate(body["tracks"]):
        raw["ref"]["id"] = f"9{number:03d}{index:05d}"
        raw["album"]["id"] = album
        raw["album_title"] = body["title"]
        raw["isrc"] = f"ZZCFF{number:03d}{index:04d}"
        addon.add(
            FakeTrack(isrc=raw["isrc"], audio=audio, content_type=kinds[source.suffix], **track)
        )
        songs.append(f"sh.tr.demo.{raw['ref']['id']}")
    replay.by_path[f"albums/{album}"] = {"path": f"albums/{album}", "status": 200, "body": body}
    return songs, audio


def native(client: SubsonicClient, catalog_id: str) -> str:
    """The native ID behind a committed catalog song (getSong is forwarded then)."""
    answer = str(client.ok("getSong", {"id": catalog_id})["song"]["id"])
    assert not answer.startswith("sh.")
    return answer


def kept(world: DeliveryWorld, song: str, timeout: float = 20.0) -> Path:
    """Until the song's audio is in the library: its file."""
    deadline = time.monotonic() + timeout
    while True:
        found = world.server.call(
            lambda: world.services.store.fetchone(
                "SELECT state, path FROM placeholders WHERE song_id = ?", [song]
            )
        )
        if found is not None and found["state"] == "delivered":
            return world.services.engine.layout.absolute(str(found["path"]))
        assert time.monotonic() < deadline, "the streamed audio was not kept"
        time.sleep(0.1)


def stream(client: SubsonicClient, song: str, wanted: str | None = None) -> Any:
    return client.request("stream", {"id": song}, headers={"range": wanted} if wanted else None)


@pytest.mark.parametrize("layout", ["flac", "opus"])
def test_an_hls_catalog_song_played_before_its_commit_is_its_library_file(
    world: DeliveryWorld,
    replay: Replay,
    addon: FakeAddon,
    client: SubsonicClient,
    monkeypatch: pytest.MonkeyPatch,
    layout: str,
) -> None:
    """A song whose add-on link is an HLS playlist, played before its album is committed:
    the joined file carries the tags its placeholder will (its title among them) and
    Shijhon's own ETag; a seek gets bytes of that file, and the library gets exactly
    those bytes."""
    monkeypatch.setattr(retain, "RECHECK_SECONDS", 0.2)
    folder = hls_audio(f"catalog-final-hls-{layout}", 6, layout)
    songs, _ = album_copy(world, replay, addon, "flac_pad", hls=folder)
    song = songs[-1]
    whole = stream(client, song)  # (its first request: nothing asked of the song before)
    title = client.ok("getSong", {"id": song})["song"]["title"]
    assert whole.status_code == 200 and whole.headers["etag"].startswith('"sf-')
    served = world.tmp / f"served-hls-{layout}.{'flac' if layout == 'flac' else 'opus'}"
    served.write_bytes(whole.content)
    assert mutagen.File(served)["title"] == [title]
    before = stream(client, song, "bytes=1000-1999")
    assert before.status_code == 206 and before.content == whole.content[1000:2000]
    assert before.headers["etag"] == whole.headers["etag"]
    client.ok("scrobble", {"id": song, "submission": "false"})  # (the commit)
    ident = native(client, song)
    assert kept(world, ident).read_bytes() == whole.content


@pytest.mark.parametrize("form", ["mp3_id3", "flac_pad", "m4a_aac_fast"])
def test_a_catalog_song_played_before_its_commit_is_its_library_file(
    world: DeliveryWorld,
    replay: Replay,
    addon: FakeAddon,
    client: SubsonicClient,
    monkeypatch: pytest.MonkeyPatch,
    form: str,
) -> None:
    """A song picked from a search, played before its album is committed: its first
    answer is in its final form (Shijhon's own ETag), with the tags its placeholder will
    carry. Its seeks before and after the commit (by the catalog ID and by the native ID)
    get bytes of that one file; the library gets exactly those bytes, and a later range
    after the keep is answered from them."""
    monkeypatch.setattr(retain, "RECHECK_SECONDS", 0.2)
    songs, audio = album_copy(world, replay, addon, form)
    song = songs[-1]  # (no song after it is opened ahead)
    expected = world.coming_form(song, audio)
    whole = stream(client, song)
    assert whole.status_code == 200 and whole.content == expected
    tag = whole.headers["etag"]
    assert tag.startswith('"sf-')
    middle = len(expected) // 2
    before = stream(client, song, f"bytes={middle}-{middle + 999}")
    assert before.status_code == 206 and before.content == expected[middle : middle + 1000]
    assert before.headers["etag"] == tag
    client.ok("scrobble", {"id": song, "submission": "false"})  # (the commit)
    ident = native(client, song)
    for asked in (song, ident):
        after = stream(client, asked, f"bytes={middle + 1000}-{middle + 1999}")
        assert after.status_code == 206 and after.content == expected[middle + 1000 : middle + 2000]
        # (Without one: Navidrome's own answer from the library file, once it is kept.)
        assert after.headers.get("etag") in (tag, None)
    path = kept(world, ident)
    assert path.read_bytes() == expected
    assert tagging.raw_tags(path)  # (a library file with its tags)
    later = stream(client, ident, f"bytes={middle + 2000}-{middle + 2999}")
    assert later.status_code == 206 and later.content == expected[middle + 2000 : middle + 3000]


def test_a_commit_during_the_first_answer_leaves_the_play_in_its_form(
    world: DeliveryWorld,
    replay: Replay,
    addon: FakeAddon,
    client: SubsonicClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The album is committed while the play's first answer is still on its way from the
    add-on (its first bytes are slow): the play is in the form it began in, and so are its
    later ranges by the native ID."""
    monkeypatch.setattr(retain, "RECHECK_SECONDS", 0.2)
    # (First bytes slow enough that the scrobble and the lookup below fit before them
    # also on a loaded runner.)
    songs, audio = album_copy(world, replay, addon, "flac_pad", first_byte_delay=3.0)
    song = songs[-1]
    expected = world.coming_form(song, audio)
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(lambda: world.client().request("stream", {"id": song}))
        time.sleep(0.3)
        client.ok("scrobble", {"id": song, "submission": "false"})  # (meanwhile)
        ident = native(client, song)
        assert not first.done()
        answer = first.result()
    assert answer.status_code == 200 and answer.content == expected
    assert answer.headers["etag"].startswith('"sf-')
    later = stream(client, ident, "bytes=1000-1999")
    assert later.status_code == 206 and later.content == expected[1000:2000]
    assert later.headers["etag"] == answer.headers["etag"]
    assert kept(world, ident).read_bytes() == expected


def test_tags_the_commit_decides_otherwise_go_into_the_tag_space(
    world: DeliveryWorld,
    replay: Replay,
    addon: FakeAddon,
    client: SubsonicClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The commit writes other tags than the play began with (an album-level detail
    decided then): the play goes on in the form it began in, and the library's file has
    the commit's tags, written into its tag space - its size and its audio as served."""
    monkeypatch.setattr(retain, "RECHECK_SECONDS", 0.2)
    engine = world.services.engine
    songs, audio = album_copy(world, replay, addon, "flac_pad")
    song = songs[-1]
    expected = world.coming_form(song, audio)
    whole = stream(client, song)
    assert whole.status_code == 200 and whole.content == expected
    monkeypatch.setattr(
        engine, "tag_hook", lambda comments: comments.__setitem__("releasedate", ["1901"])
    )
    client.ok("scrobble", {"id": song, "submission": "false"})
    ident = native(client, song)
    seek = stream(client, ident, "bytes=2000-2999")
    assert seek.status_code == 206 and seek.content == expected[2000:3000]
    assert seek.headers["etag"] == whole.headers["etag"]
    library = kept(world, ident)
    data = library.read_bytes()
    assert len(data) == len(expected) and data != expected
    assert tagging.raw_tags(library)["releasedate"] == ["1901"]
    space = _flac_metadata_end(expected)  # (its tag space: the metadata blocks)
    assert _flac_metadata_end(data) == space and data[space:] == expected[space:]


def _flac_metadata_end(data: bytes) -> int:
    """Where a FLAC file's audio starts (after its last metadata block)."""
    at = 4
    while True:
        last, size = data[at] & 0x80, int.from_bytes(data[at + 1 : at + 4], "big")
        at += 4 + size
        if last:
            return at


def test_a_play_whose_tags_cannot_be_had_is_served_as_the_add_on_sends_it(
    world: DeliveryWorld, replay: Replay, addon: FakeAddon, client: SubsonicClient
) -> None:
    """The catalog cannot give the song's album when the play begins: no tags to serve
    it with - the add-on's file as it is, as before, and the reason logged. A fetch for
    the library is no play: it is as it was too."""
    from tests.harness.logs import collected

    songs, audio = album_copy(world, replay, addon, "flac_pad")
    song = songs[-1]
    album = song.removeprefix("sh.tr.demo.")[:4] + "00355"
    replay.failing[f"albums/{album}"] = 503
    try:
        with collected("shijhon.delivery.playback") as log:
            answer = stream(client, song)
    finally:
        replay.failing.pop(f"albums/{album}", None)
    assert answer.status_code == 200 and answer.content == audio.read_bytes()
    assert not answer.headers.get("etag", "").startswith('"sf-')
    assert any("served as the add-on sends it" in line for line in log)

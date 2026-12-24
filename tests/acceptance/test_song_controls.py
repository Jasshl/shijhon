"""Private dashboard playback and undoable feedback on actual rendered rows."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Iterator
from unittest.mock import AsyncMock

import pytest

from shijhon.playlists.model import PlaylistError, Track
from tests.acceptance.test_G_new_releases import (
    ADMIN_PASSWORD,
    ADMIN_USER,
    OTHER,
    PASSWORD,
    Scene,
)
from tests.acceptance.test_G_new_releases import scene as scene
from tests.conftest import NavidromeFactory
from tests.harness.collection import prepare_collection
from tests.harness.dashboard import Browser, forms
from tests.harness.delivery import delivery_world
from tests.harness.fake_addon import FakeTrack
from tests.harness.library import Album, write_album
from tests.harness.library import Track as LibraryTrack
from tests.harness.replay import Replay

JSON = {"accept": "application/json"}


@pytest.fixture(scope="module")
def listeners(scene: Scene) -> Iterator[tuple[Browser, Browser]]:
    mine, other = Browser(scene.world.server.base_url), Browser(scene.world.server.base_url)
    try:
        assert mine.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
        assert other.sign_in(OTHER, PASSWORD).status_code == 303
        yield mine, other
    finally:
        mine.close()
        other.close()


def links(page: str) -> list[str]:
    return re.findall(r'data-song-preview href="([^"]+)"', page)


def test_full_songs_seek_to_the_trailing_m4a_index_without_playback_writes(
    navidrome_factory: NavidromeFactory,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nd = navidrome_factory()
    album = Album("Paper Fold", "Windows", (LibraryTrack("Paper Sky", 1, seconds=330),), fmt="m4a")
    (file,) = write_album(nd.music, album)
    assert file.read_bytes().rfind(b"moov") > 4 * 1024 * 1024
    nd.scan(full=True)
    with delivery_world(
        nd, tmp_path_factory.mktemp("preview"), catalog=Replay().catalog()
    ) as world:
        prepare_collection(nd, world.server)
        source = world.addon("Trailing index")
        world.add_source(source)
        source.add(FakeTrack(isrc="ZZSHJ0000093", audio=file, content_type="audio/mp4"))
        taste = world.services.taste
        assert taste
        client = nd.client()
        browser = Browser(world.server.base_url)
        try:
            assert browser.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
            found = client.ok("search3", {"query": "Paper Sky"})["searchResult3"]["song"][0]
            picks = [Track(id=found["id"], artist="Paper Fold", title="Paper Sky")]
            monkeypatch.setattr(
                "shijhon.playlists.discovery.suggestions", AsyncMock(return_value=picks)
            )
            tune = browser.submit("discovery/tune", {"action": "start"})
            audio = re.search(
                r'<audio [^>]+src="([^"]+)"', browser.get(tune.headers["location"]).text
            )
            assert audio
            collection = browser.get("collection?show=server&scope=song&search=Paper+Sky")
            catalog = browser.get("collection/catalog?q=northern+horizon")
            golden = next(p for p in links(catalog.text) if "golden pilots" in browser.get(p).text)
            for path in (links(collection.text)[0] + "/preview", audio[1], golden + "/preview"):
                song = browser.get(path)
                assert song.status_code == 200
                assert song.headers["content-type"] in {"audio/mp4", "audio/x-m4a", "audio/m4a"}
                total = len(song.content)
                assert total > 4 * 1024 * 1024 and song.content.rfind(b"moov") > 4 * 1024 * 1024
                for start, end in [
                    (0, 1),
                    (total - 100000, total - 99001),
                    (total - 128, total - 1),
                ]:
                    seek = browser.get(path, headers={"Range": f"bytes={start}-{end}"})
                    assert seek.status_code == 206
                    assert seek.headers["content-range"] == f"bytes {start}-{end}/{total}"
                    assert seek.content == song.content[start : end + 1]
            # The fallback must decode the whole song without creating a catalog release.
            copy = browser.get(golden + "/preview?format=mp3")
            assert copy.status_code == 200 and copy.headers["content-type"] == "audio/mpeg"
            decoded = subprocess.run(
                [
                    "ffmpeg", "-v", "error", "-nostdin", "-f", "mp3", "-i", "pipe:0",
                    "-ar", "8000", "-ac", "1", "-f", "s16le", "pipe:1",
                ],
                input=copy.content, stdout=subprocess.PIPE, timeout=30, check=True,
            ).stdout  # fmt: skip
            assert 329.9 <= len(decoded) / 16000 < 330.2 and any(decoded[-16000:])
            world.server.call(taste.logs.flush)
            assert not world.server.call(lambda: taste.store.fetchall("SELECT * FROM taste_plays"))
            assert not world.placeholder_rows()
            assert not client.ok("getSong", {"id": found["id"]})["song"].get("playCount")
        finally:
            browser.close()
            client.close()


def test_native_playback_requires_the_same_session_and_checks_access_on_each_range(
    scene: Scene, listeners: tuple[Browser, Browser], monkeypatch: pytest.MonkeyPatch
) -> None:
    mine, other = listeners
    playlist = scene.world.services.playlists
    assert playlist
    # Collection durations include fractional seconds. Playlist snapshots use whole seconds.
    scene.call(
        lambda: scene.world.services.store.execute(
            "UPDATE collection_tracks SET duration=181.45 WHERE title='Low Fences'"
        )
    )
    page = mine.get("collection?show=server&scope=song&search=Low+Fences")
    assert page.status_code == 200 and "Low Fences" in page.text
    assert "media-src 'self'" in page.headers["Content-Security-Policy"]
    path = links(page.text)[0]
    assert mine.csrf() not in path and "Fences" not in path
    direct = mine.get(path)
    assert direct.status_code == 200 and "Low Fences" in direct.text
    assert direct.headers["referrer-policy"] == "no-referrer"
    clip = path + "/preview"
    assert f'src="{clip}"' in direct.text and 'preload="none"' in direct.text
    assert f'src="{clip}?format=mp3"' in direct.text
    assert other.get(path).status_code == 404 and other.get(clip).status_code == 404
    assert mine.get(clip, headers={"sec-fetch-site": "cross-site"}).status_code == 403
    probe = mine.get(clip, headers={"Range": "bytes=0-1"})
    assert probe.status_code == 206 and len(probe.content) == 2
    audio = mine.get(clip)
    assert audio.status_code == 200 and audio.headers["content-type"].startswith("audio/")
    assert audio.content[:2] == probe.content and len(audio.content) > 2
    head = mine.http.head(clip)
    assert head.status_code == 200 and not head.content
    assert int(head.headers["content-length"]) == len(audio.content)
    tail = mine.get(clip, headers={"Range": "bytes=-1024"})
    assert tail.status_code == 206 and tail.content == audio.content[-1024:]
    assert mine.get(clip, headers={"Range": "bytes=9000000-"}).status_code == 416
    denied = AsyncMock(side_effect=PlaylistError("Song unavailable"))
    monkeypatch.setattr(playlist, "native_track", denied)
    assert mine.get(clip, headers={"Range": "bytes=1024-"}).status_code == 403
    denied.assert_awaited_once()


def test_catalog_search_and_album_previews_have_no_play_or_library_side_effects(
    scene: Scene, listeners: tuple[Browser, Browser]
) -> None:
    mine, _ = listeners
    world = scene.world
    taste = world.services.taste
    assert taste
    source = world.addon("Song list preview")
    world.add_source(source)
    source.add(
        FakeTrack(
            isrc="ZZSHJ0000093", audio=world.audio("preview", "mp3"), content_type="audio/mpeg"
        )
    )

    def plays() -> list[str]:
        scene.call(taste.logs.flush)
        return [
            r[0]
            for r in scene.call(
                lambda: taste.store.fetchall(
                    "SELECT song_id FROM taste_plays WHERE owner_id=?", [scene.owner]
                )
            )
        ]

    before = world.placeholder_rows(), plays()
    found = mine.get("collection/catalog?q=northern+horizon")
    assert 0 < len(links(found.text)) <= 12
    assert "Start a mix from this song" in found.text and 'class="artist-mix"' in found.text
    album = mine.get("collection/catalog?album=sh.al.demo.900000133")
    assert len(links(album.text)) == 9
    for page in [found, album]:
        target = next(path for path in links(page.text) if "golden pilots" in mine.get(path).text)
        audio = mine.get(target + "/preview")
        assert audio.status_code == 200 and audio.content
        assert audio.headers["content-type"] == "audio/mpeg"
    assert (world.placeholder_rows(), plays()) == before


def test_feedback_and_immediate_undo_are_bound_to_this_row_and_owner(
    scene: Scene, listeners: tuple[Browser, Browser]
) -> None:
    mine, other = listeners
    taste = scene.world.services.taste
    assert taste
    page = mine.get("collection/catalog?q=northern+horizon")
    path, second = links(page.text)[:2]
    action = {"action": "love", "csrf": mine.csrf()}
    assert mine.post(path, {"action": "love"}).status_code == 403
    assert other.post(path, {**action, "csrf": other.csrf()}).status_code == 404
    assert mine.post(path, {**action, "action": "unknown"}).status_code == 400
    assert mine.post(path[:-16] + "invalid", action).status_code == 404
    for choice in ("love", "more", "less", "snooze", "hide_song", "hide_artist", "exclude"):
        assert f'data-reaction="{choice}"' in page.text
        posted = mine.post(path, {**action, "action": choice, "id": "wrong"}, headers=JSON)
        assert posted.status_code == 200, posted.text
        undo = posted.json()["undo"]
        assert undo and posted.json()["message"]
        if choice == "love":
            entries = scene.call(lambda: taste.steering.entries(scene.owner))
            assert any(e.action == "love" and e.item_id == "sh.tr.demo.900000142" for e in entries)
        if choice in ("snooze", "hide_song"):
            assert "sh.tr.demo.900000142" in taste.steering.hidden_now(scene.owner).songs
            assert not taste.steering.hidden_now(scene.other).songs
        change = {**action, "action": "undo", "undo": undo}
        assert mine.post(second, change, headers=JSON).status_code == 400
        assert mine.post(path, change, headers=JSON).status_code == 200
        assert mine.post(path, change, headers=JSON).status_code == 400
    # Without a script, the page itself offers Undo.
    posted = mine.post(path, action)
    assert "Loved" in posted.text
    undone = mine.post(path, {**forms(posted.text)[""], "action": "undo"})
    assert "Change undone." in undone.text

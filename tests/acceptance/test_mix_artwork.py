"""Private dashboard covers through the same artwork path as music apps."""

from __future__ import annotations

import json
import re
import shutil
import time
from contextlib import closing
from pathlib import Path

from shijhon.dashboard.artwork import image_id, tiles
from shijhon.playlists.model import Definition
from tests.conftest import NavidromeFactory
from tests.harness.dashboard import Browser
from tests.harness.delivery import delivery_world
from tests.harness.library import cover_image, simple_album, write_album
from tests.harness.navidrome import ADMIN_PASSWORD, ADMIN_USER
from tests.harness.replay import Replay


def test_preview_tiles_take_distinct_albums_and_skip_invalid_ids() -> None:
    assert tiles(
        [
            {"id": "../unknown"},
            {"id": "a", "artist": "May", "album": "Waves"},
            {"id": "b", "artist": "May", "album": "Waves"},
            {"id": "sh.tr.demo.1", "release": "demo:2"},
            {"id": "sh.tr.demo.3", "release": "demo:2"},
            {"id": "sh.tr.demo.4"},
            {"id": "e", "artist": "Rue", "album": "Waves"},
            {"id": "f"},
        ]
    ) == ["mf-a", "sh.al.demo.2", "sh.tr.demo.4", "mf-e"]
    assert image_id("artist", "demo:9") == "sh.ar.demo.9"
    assert image_id("album", "sh.tr.demo.1") == ""
    assert image_id("song", "https://example.invalid/a") == ""


def test_mix_artwork_uses_native_covers_and_the_owners_preview(
    navidrome_factory: NavidromeFactory, tmp_path: Path
) -> None:
    nd = navidrome_factory()
    for color in ("red", "green", "blue", "yellow"):
        (song,) = write_album(nd.music, simple_album("Inkwell", f"{color} album", 1))
        shutil.copyfile(cover_image(color), song.parent / "cover.jpg")
    nd.scan(full=True)
    nd.wait_artwork()
    listener = ("listener", "test-password")
    owner = nd.create_user(*listener)
    with closing(nd.client(*listener)) as native:
        tracks = native.ok("search3", {"query": ""})["searchResult3"]["song"]
        assert len(tracks) == 4
        playlist = native.ok(
            "createPlaylist", [("name", "Colors"), *(("songId", t["id"]) for t in tracks)]
        )["playlist"]
        nd.wait_artwork()  # Playlists have their own artwork job after publication.
        current = native.ok("getPlaylist", {"id": playlist["id"]})["playlist"]
        art = current["coverArt"]
        # A plain pl- ID before this job completes can return a generic icon.
        assert art.startswith("pl-" + playlist["id"] + "_")
        cover = native.request("getCoverArt", {"id": art, "size": 300})
        assert cover.headers["content-type"].startswith("image/")
        albums = [
            native.request("getCoverArt", {"id": t["coverArt"], "size": 300}).content
            for t in tracks
        ]
        assert len(set(albums)) == 4 and cover.content not in albums

    replay = Replay()
    with (
        delivery_world(nd, tmp_path, catalog=replay.catalog()) as world,
        closing(Browser(world.server.base_url)) as browser,
        closing(Browser(world.server.base_url)) as other,
    ):
        assert browser.sign_in(*listener).status_code == 303
        assert other.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
        service = world.services.playlists
        assert service

        async def make() -> str:
            mix = await service.repo.create(owner, Definition(name="Colors"))
            await service.repo.store.execute(
                "UPDATE playlist_mixes SET playlist_id=? WHERE id=?", [playlist["id"], mix]
            )
            data = {
                "selected": [
                    *tracks[:3],
                    {"id": "sh.tr.demo.900000206", "release": "demo:900000296"},
                ]
            }
            await service.repo.store.execute(
                "INSERT INTO playlist_runs(id,mix,created,state,data) VALUES(?,?,?,'preview',?)",
                ["colors", mix, time.time(), json.dumps(data)],
            )
            return mix

        mix = world.server.call(make)
        path = f"artwork/mix/{mix}"
        page = browser.get("discovery")
        assert page.status_code == 200 and page.text.count(f'src="/shijhon/{path}/') == 4
        assert browser.get(path).content == cover.content
        assert other.get(path).status_code == 404
        assert other.get(path + "/0").status_code == 404
        assert browser.get(path + "/4").status_code == 404
        for index, album in enumerate(albums[:3]):
            assert browser.get(f"{path}/{index}").content == album

        csrf = browser.csrf()
        env = world.app.dashboard.env
        template = env.from_string(
            '{% from "_artwork.html" import item_cover with context %}'
            '{{ item_cover("album", "sh.al.demo.900000296", "Nightfall") }}'
        )
        markup = template.render(csrf=csrf)
        assert csrf not in markup and 'loading="lazy"' in markup
        url = re.search(r'src="([^"]+)"', markup)[1]
        assert other.get(url).status_code == 404
        assert browser.get(url, headers={"sec-fetch-site": "cross-site"}).status_code == 403
        assert browser.get(url[:-1] + "1").status_code == 404
        assert replay.artwork_requests == 0
        image = browser.get(url)
        assert image.content == cover_image("blue").read_bytes()
        assert image.headers["cache-control"] == "no-store"
        assert browser.get(path + "/3").content == image.content
        assert not world.server.call(
            lambda: world.services.store.fetchone("SELECT 1 FROM releases")
        )

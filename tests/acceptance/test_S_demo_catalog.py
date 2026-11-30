"""Suite S - the demo catalog, as a new installation's Add-ons page walks through it,
against a real Navidrome and a stand-in Internet Archive with invented releases
(``tests.harness.fake_archive``).

Shown: the first steps show the demo add-on's address; pasted under Add add-on with the
network left as it is, it is added like any add-on, Use its catalog chooses its catalog
and Shijhon restarts; started again, a search shows its albums, an album opens with its
tracks, a song plays through Shijhon from the Archive's file, and an album added to the
library carries its license in its files and on the Licenses and credits page. Removed
like any add-on, the album added stays and nothing reaches the Archive through it any more.
Before it is added, its manifest answers and nothing else does.
"""

from __future__ import annotations

import html
import time
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from mutagen.flac import FLAC

from shijhon import demo
from shijhon.delivery.netpolicy import Reach, policy_client
from shijhon.views.ids import CatalogId
from tests.conftest import NavidromeFactory
from tests.harness.collection import prepare_collection
from tests.harness.dashboard import PATH, Browser
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.fake_archive import BY, FakeArchive
from tests.harness.navidrome import ADMIN_PASSWORD, ADMIN_USER
from tests.harness.running import RunningServer

LANTERNS = "mun014_paper_lanterns"


@pytest.fixture(scope="module")
def archive() -> Iterator[tuple[FakeArchive, str]]:
    fake = FakeArchive()

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        await fake.asgi(scope, receive, send)

    served = RunningServer(app, lifespan="off")
    served.start()
    try:
        yield fake, f"http://archive.test:{served.port}"
    finally:
        served.stop()


def saved(world: DeliveryWorld, section: str) -> dict[str, str]:
    async def read() -> dict[str, str]:
        rows = await world.services.store.fetchall(
            "SELECT key, value FROM saved_settings WHERE section = ?", [section]
        )
        return {row["key"]: row["value"] for row in rows}

    return world.server.call(read)


def signed_in(world: DeliveryWorld) -> Browser:
    browser = Browser(world.server.base_url)
    assert browser.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
    return browser


def added(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [e for e in entries if str(e.get("id", "")).startswith("sh.")]


def asked_through(world: DeliveryWorld, path: str) -> int:
    """The status of a request to the demo's ``path`` by a client Shijhon makes for add-ons;
    raises ``httpx.ConnectError`` when it is not answered."""

    async def ask() -> int:
        async with policy_client(Reach.PUBLIC, resolver=world.app.resolver) as http:
            return (await http.get(f"{demo.ADDRESS}{path}")).status_code

    status: int = world.server.call(ask)
    return status


def test_the_first_steps_walk_through_the_demo_add_on_whose_songs_play(
    navidrome_factory: NavidromeFactory,
    tmp_path_factory: pytest.TempPathFactory,
    archive: tuple[FakeArchive, str],
) -> None:
    fake, api = archive
    nd = navidrome_factory()
    tmp = tmp_path_factory.mktemp("demo-catalog")
    with delivery_world(nd, tmp, demo_archive=api) as first:
        asked: list[str] = []
        first.app.restarter = lambda: asked.append("restart")
        # Before it is added, its manifest answers, and nothing that would ask the Archive.
        assert asked_through(first, "/manifest.json") == 200
        fake.clear()
        for path in ("/search?q=lanterns", f"/album/{LANTERNS}", "/stream/x~1"):
            with pytest.raises(httpx.ConnectError):
                asked_through(first, path)
        assert fake.asked() == []
        admin = signed_in(first)
        try:
            page = html.unescape(admin.get("addons").text)
            steps = page.split('class="first-steps"')[1].split("</section>")[0]
            assert (
                "This demo add-on has Creative Commons music from the Internet Archive, and"
                " Shijhon runs it itself:"
            ) in steps
            assert f'<code id="demo-address">{demo.MANIFEST}</code>' in steps
            assert 'data-copy="demo-address"' in steps and "static/copy.js" in page
            # Step 1: pasted under Add add-on, the network left as the form has it.
            form = admin.form("addons", "addons")
            assert form["reach"] == "public"
            pressed = admin.post("addons", {**form, "manifest": demo.MANIFEST})
            assert pressed.status_code == 303
            page = html.unescape(admin.get("addons").text)
            assert (
                f"{demo.NAME} added at the end of the list. It supplies a catalog: press Use"
                " its catalog on its row to show it in apps."
            ) in page
            (stored,) = first.server.call(first.services.sources.stored)
            assert (stored.name, stored.base_url, stored.reach) == (
                demo.NAME,
                demo.MANIFEST,
                Reach.PUBLIC,
            )
            # (The stand-in Archive is on this machine; the real one is public.)
            first.server.call(
                lambda: first.services.sources.update(stored.id, reach=Reach.LOOPBACK)
            )
            # Step 2: Use its catalog, and Shijhon restarts.
            pressed = admin.submit("addons", {}, f"addons/{stored.id}/catalog")
            assert pressed.status_code == 303 and "/restarting?" in pressed.headers["location"]
            time.sleep(0.8)
            assert asked == ["restart"]
        finally:
            admin.close()
            first.app.restarting = False  # (the test starts it again, below)
        assert saved(first, "catalog")["addon"] == f'"{demo.NAME}"'
    # Started again, as the restart starts it.
    with delivery_world(nd, tmp, demo_archive=api, warm_ahead_depth=0) as second:
        prepare_collection(nd, second.server)
        client = second.client()
        try:
            found = client.ok("search3", {"query": "lanterns"})["searchResult3"]
            albums = {a["name"]: a["id"] for a in added(found.get("album", []))}
            assert "Paper Lanterns" in albums and "Lanterns For Sale" in albums  # (BY-NC-SA)
            assert not {"Lanterns Without A License", "Lanterns Of Unknown Standing"} & set(albums)
            album = client.ok("getAlbum", {"id": albums["Paper Lanterns"]})["album"]
            titles = [s["title"] for s in album["song"]]
            assert titles == ["First Light", "Paper Lanterns", "Low Tide"]
            # A song plays through Shijhon, from the Archive's own file.
            rooms = client.ok("search3", {"query": "rooms"})["searchResult3"]
            (live,) = [a["id"] for a in added(rooms["album"]) if a["name"] == "Three Rooms (Live)"]
            song = client.ok("getAlbum", {"id": live})["album"]["song"][0]
            assert song["title"] == "North Room"
            audio = second.audio("north-room")
            fake.audio[("three-rooms-live", "01_North_Room.flac")] = audio.read_bytes()
            played = client.request("stream", {"id": song["id"]})
            assert played.status_code == 200
            assert played.content == second.catalog_play(played, song["id"], audio)
            assert "download three-rooms-live/01_North_Room.flac" in fake.asked("download")
        finally:
            client.close()
        # Added to the library: its license and Archive page in the files' tags and on the
        # Licenses and credits page.
        parsed = CatalogId.parse(albums["Paper Lanterns"])
        assert parsed is not None
        catalog = second.services.catalog
        assert catalog is not None
        release = second.server.call(lambda: catalog.album(parsed.ref.id))
        assert release.license == "CC BY 3.0"
        assert release.license_url == BY.replace("http:", "https:")
        assert release.source_url == f"https://archive.org/details/{LANTERNS}"
        second.materialize(release)
        files = {FLAC(path)["title"][0]: FLAC(path) for path in second.placeholder_files()}
        assert files["First Light"]["license"] == [release.license_url]
        assert release.source_url in files["First Light"]["copyright"][0]
        admin = signed_in(second)
        try:
            credits = html.unescape(admin.get("collection/credits").text)
            assert "Paper Lanterns" in credits and f'href="{release.source_url}"' in credits
            # Removed like any add-on, with its row's Remove.
            (stored,) = second.server.call(second.services.sources.stored)
            assert f'action="{PATH}/addons/{stored.id}/remove"' in admin.get("addons").text
            pressed = admin.submit("addons", {}, f"addons/{stored.id}/remove")
            assert pressed.status_code == 303
        finally:
            admin.close()
        assert second.server.call(second.services.sources.stored) == []
        assert len(second.placeholder_files()) == 3  # the album added stays
        # Nothing reaches the Archive through it any more; its manifest still answers.
        fake.clear()
        with pytest.raises(httpx.ConnectError):
            asked_through(second, "/search?q=lanterns")
        assert asked_through(second, "/manifest.json") == 200 and fake.asked() == []

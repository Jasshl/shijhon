"""Albums with a joined artist name on the dashboard (owner, 2026-12-06): out of the way at
the end of the Catalog page, for administrators only; the albums the album pass holds
without a confirmed list, each with its proposed names; a confirmation lists the album in
the background and the page says how it went. Viewing writes nothing."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator

import pytest

from tests.acceptance.test_album_artist_lists import album_of, raw_tags
from tests.conftest import NavidromeFactory
from tests.harness.dashboard import PATH, Browser
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.library import Album, Track, write_album
from tests.harness.navidrome import ADMIN_PASSWORD, ADMIN_USER

LISTENER, LISTENER_PASSWORD = "listener", "listener-password-for-tests"
JOINED, NAMES = "Kova Rene & Pell Darro", ["Kova Rene", "Pell Darro"]
LATER = 4_000_000_000.0  # a retry far ahead: not due


@pytest.fixture(scope="module")
def world(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[DeliveryWorld]:
    nd = navidrome_factory()
    nd.create_user(LISTENER, LISTENER_PASSWORD)
    with delivery_world(
        nd, tmp_path_factory.mktemp("joined"), catalog_settings={"artist_lists_library": True}
    ) as w:
        w.app.dashboard.attempts.limit = 10_000
        yield w


@pytest.fixture
def admin(world: DeliveryWorld) -> Iterator[Browser]:
    browser = Browser(world.server.base_url)
    assert browser.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
    yield browser
    browser.close()


def hold(world: DeliveryWorld, album_id: str, artist: str, state: str, reason: str) -> None:
    async def write() -> None:
        await world.services.store.execute(
            "INSERT INTO album_artist_lists (album_id, artist, state, reason, evidence,"
            " updated_at, retry_at) VALUES (?, ?, ?, ?, '[]', 0, ?)",
            [album_id, artist, state, reason, LATER],
        )

    world.server.call(write)


def record(world: DeliveryWorld, album_id: str) -> dict[str, object]:
    async def read() -> dict[str, object]:
        row = await world.services.store.fetchone(
            "SELECT * FROM album_artist_lists WHERE album_id = ?", [album_id]
        )
        return dict(row) if row is not None else {}

    return world.server.call(read)


def test_held_joined_albums_are_confirmed_from_a_page_the_catalog_page_folds_away(
    world: DeliveryWorld, admin: Browser
) -> None:
    nd = world.nd
    album = Album(JOINED, "Twin Lights", (Track("Light One", 1), Track("Light Two", 2)),
                  folder="joined/a")  # fmt: skip
    failed = Album("Odo Fell & Rhea Moss", "Far Shore", (Track("Shore One", 1),),
                   folder="joined/b")  # fmt: skip
    paths = write_album(nd.music, album)
    write_album(nd.music, failed)
    nd.scan(targets=["joined/a", "joined/b"])
    album_id, failed_id = album_of(nd, "joined/a"), album_of(nd, "joined/b")
    tags = {p.name: raw_tags(p) for p in paths}
    assert 'id="joined-artists"' not in admin.get("catalog").text  # (none held yet)
    hold(world, album_id, JOINED, "held", "release_partial")
    hold(world, failed_id, "Odo Fell & Rhea Moss", "failed", "catalog: down")
    catalog = admin.get("catalog").text
    fold = catalog.split('id="joined-artists"')[1].split("</details>")[0]
    assert catalog.index('id="joined-artists"') > catalog.index("Save changes")  # (at the end)
    assert "<details" in catalog.split('id="joined-artists"')[0][-80:]  # (folded)
    assert f'href="{PATH}/catalog/joined-artists"' in fold
    page = admin.get("catalog/joined-artists").text
    assert "Twin Lights" in page and JOINED.replace("&", "&amp;") in page
    assert "<li>Kova Rene</li><li>Pell Darro</li>" in page
    assert "Far Shore" not in page  # (a catalog that failed: asked again first)
    assert {p.name: raw_tags(p) for p in paths} == tags  # (viewing writes nothing)
    # A form without its token is refused.
    form = {"album": album_id, "artist": JOINED, "title": "Twin Lights"}
    assert admin.post("catalog/joined-artists/confirm", form).status_code == 403
    answer = admin.post("catalog/joined-artists/confirm", {**form, "csrf": admin.csrf()})
    assert answer.status_code == 303
    deadline = time.monotonic() + 60
    while record(world, album_id).get("state") != "written" and time.monotonic() < deadline:
        time.sleep(0.2)
    done = record(world, album_id)
    assert (done["state"], done["source"]) == ("written", "owner")
    assert json.loads(str(done["names"])) == NAMES
    for path in paths:
        assert raw_tags(path) == {**tags[path.name], "albumartists": NAMES}, path.name
    page = admin.get("catalog/joined-artists").text
    assert "“Twin Lights” is listed under Kova Rene and Pell Darro." in page
    assert f'name="album" value="{album_id}"' not in page  # (no longer offered)
    assert 'id="joined-artists"' not in admin.get("catalog").text


def test_only_an_administrator_sees_or_confirms(world: DeliveryWorld) -> None:
    listener = Browser(world.server.base_url)
    try:
        assert listener.sign_in(LISTENER, LISTENER_PASSWORD).status_code == 303
        assert listener.get("catalog/joined-artists").status_code == 403
        answer = listener.post(
            "catalog/joined-artists/confirm",
            {"csrf": listener.csrf(), "album": "x", "artist": JOINED},
        )
        assert answer.status_code == 403
    finally:
        listener.close()

"""For every add-on: a release with a declared license carries its credit into the files
Shijhon writes and onto the Licenses and credits page; and a new installation's Add-ons
page leads through its first steps, starting with the demo add-on's address."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator

import pytest
from mutagen.flac import FLAC

from shijhon import demo
from shijhon.dashboard import saved as dashboard_saved
from tests.conftest import NavidromeFactory
from tests.harness.collection import prepare_collection
from tests.harness.dashboard import PATH, Browser
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.engine import catalog_release
from tests.harness.navidrome import ADMIN_PASSWORD, ADMIN_USER

LICENSE_URL = "https://creativecommons.org/licenses/by-sa/4.0/"
SOURCE = "https://music.example.invalid/releases/open-lanterns"


@pytest.fixture(scope="module")
def world(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[DeliveryWorld]:
    nd = navidrome_factory()
    with delivery_world(nd, tmp_path_factory.mktemp("credits"), warm_ahead_depth=0) as w:
        w.app.dashboard.attempts.limit = 10_000
        prepare_collection(nd, w.server)
        yield w


@pytest.fixture
def admin(world: DeliveryWorld) -> Iterator[Browser]:
    browser = Browser(world.server.base_url)
    assert browser.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
    yield browser
    browser.close()


def test_a_licensed_release_s_credit_is_in_its_files_and_on_the_credits_page(
    world: DeliveryWorld, admin: Browser
) -> None:
    base = catalog_release("open-lanterns", "Open Lanterns", "Various Artists", 2)
    tracks = tuple(
        dataclasses.replace(track, artist=f"Guest {n}") for n, track in enumerate(base.tracks, 1)
    )
    release = dataclasses.replace(
        base, tracks=tracks, license="CC BY-SA 4.0", license_url=LICENSE_URL, source_url=SOURCE
    )
    unlicensed = catalog_release("closed-lanterns", "Closed Lanterns", "Someone", 1)
    world.materialize(release)
    world.materialize(unlicensed)
    files = {FLAC(path)["title"][0]: FLAC(path) for path in world.placeholder_files()}
    first = files["Open Lanterns Song 1"]
    assert first["license"] == [LICENSE_URL]
    assert first["copyright"] == [
        f"2020 Guest 1. Licensed to the public under {LICENSE_URL} verify at {SOURCE}"
    ]
    assert first["comment"][0].startswith('"Open Lanterns Song 1" by Guest 1, CC BY-SA 4.0')
    plain = files["Closed Lanterns Song 1"]
    assert not {"license", "copyright", "comment"} & set(plain.keys())
    # Navidrome reads the comment from the file, as it does any file's.
    world.nd.scan()
    found = world.nd.client().ok("search3", {"query": "Open Lanterns Song 1", "albumCount": 0})
    songs = {s["title"]: s.get("comment", "") for s in found["searchResult3"]["song"]}
    assert songs["Open Lanterns Song 1"] == first["comment"][0]
    # The credits page, for every account: the declaration said as one, each song's artist.
    page = admin.get("collection/credits").text
    assert "Each license is the one declared by whoever uploaded the release" in page
    assert '<th scope="row">Open Lanterns<span class="cell-sub">' in page
    assert "“Open Lanterns Song 2” by Guest 2, CC BY-SA 4.0" in page
    assert f'<a href="{SOURCE}"' in page and "Closed Lanterns" not in page
    assert (
        f'<a href="{PATH}/collection/credits">Licenses and credits' in admin.get("collection").text
    )


def test_a_new_installation_s_first_steps_start_with_the_demo_add_on_s_address(
    world: DeliveryWorld, admin: Browser
) -> None:
    world.clear_sources()
    page = admin.get("addons").text
    strip = page.split('class="first-steps"')[1].split("</section>")[0]
    assert f'<code id="demo-address">{demo.MANIFEST}</code>' in strip
    assert strip.count('class="is-done"') == 0
    assert f'action="{PATH}/addons/demo"' not in page  # (added like any add-on)
    addon = world.addon("First")
    source = world.add_source(addon)
    try:
        strip = admin.get("addons").text.split('class="first-steps"')[1].split("</section>")[0]
        assert strip.count('class="is-done"') == 1  # an add-on is in the list
        (stored,) = world.server.call(world.services.sources.stored)
        world.server.call(lambda: _delivered(world, source))
        assert (
            world.server.call(lambda: world.app.dashboard._first_steps([stored], True, True))
            is None
        )
    finally:
        world.clear_sources()


async def _delivered(world: DeliveryWorld, source_id: int) -> None:
    (source,) = [s for s in await world.services.sources.enabled() if s.id == source_id]
    world.services.sources.succeeded(source, 0.4)


def test_don_t_show_again_hides_the_first_steps_for_good(
    world: DeliveryWorld, admin: Browser
) -> None:
    world.clear_sources()
    page = admin.get("addons").text
    assert 'class="first-steps"' in page
    assert f'action="{PATH}/addons/first-steps"' in page
    try:
        answer = admin.post("addons/first-steps", {"csrf": admin.csrf()})
        assert answer.status_code == 303
        page = admin.get("addons").text
        assert 'class="first-steps"' not in page  # nothing done, and still hidden
        assert "Add add-on" in page  # the rest of the page as before
    finally:
        world.server.call(
            lambda: world.app.dashboard.saved.put(
                "first-steps", {"hidden": dashboard_saved.REMOVE}, "test"
            )
        )
    assert 'class="first-steps"' in admin.get("addons").text

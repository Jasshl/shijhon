"""The library's album grouping (Navidrome 0.65's album rule) against a real Navidrome:
Shijhon notes the rule it first sees, pauses additions when the library's "Album
grouping" changes and says why on Diagnostics and ``/health``, goes on once the rule is
set back or kept on the dashboard, and does not complete owned albums under a grouping by
folder (``navidrome/album_rule.py``)."""

from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from shijhon.matching.grouping import DEFAULT_RULE, PREVIOUS_RULE
from shijhon.placeholders.engine import MaterializeError
from tests.conftest import NavidromeFactory
from tests.harness.dashboard import Browser
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.engine import catalog_release
from tests.harness.library import Album, Track, write_album
from tests.harness.navidrome import ADMIN_PASSWORD, ADMIN_USER, NavidromeInstance

OWNED = Album("Invented Grouping Band", "Quiet Engines", (Track("Engine One", 1),))


@pytest.fixture(scope="module")
def world(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[DeliveryWorld]:
    nd = navidrome_factory()
    write_album(nd.music, OWNED)
    nd.scan(full=True)
    with delivery_world(nd, tmp_path_factory.mktemp("grouping")) as w:
        yield w


@pytest.fixture
def admin(world: DeliveryWorld) -> Iterator[Browser]:
    browser = Browser(world.server.base_url)
    assert browser.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
    yield browser
    browser.close()


def set_grouping(nd: NavidromeInstance, spec: str) -> None:
    """The library's "Album grouping" as an administrator sets it in Navidrome's library
    settings ("": the global one). Navidrome rescans the library in full."""
    library = nd.native("GET", "library/1").json()
    answer = nd.native("PUT", "library/1", json={**library, "pidAlbum": spec})
    assert answer.status_code == 200, answer.text
    assert nd.native("GET", "library/1").json()["pidAlbum"] == spec


def health(world: DeliveryWorld, wanted: str) -> str:
    """``/health``'s grouping state once it is ``wanted`` (a result is kept a few seconds),
    or as it is after half a minute."""
    deadline = time.monotonic() + 30
    while True:
        found = str(httpx.get(world.server.base_url + "/health").json().get("grouping"))
        if found == wanted or time.monotonic() > deadline:
            return found
        time.sleep(0.5)


def owned_album_id(world: DeliveryWorld) -> str:
    listed = world.nd.client().ok("getAlbumList2", {"type": "alphabeticalByName", "size": "50"})
    return next(a["id"] for a in listed["albumList2"]["album"] if a["name"] == OWNED.title)


def test_navidromes_answers_name_the_rule_shijhon_follows(world: DeliveryWorld) -> None:
    """A new library has 0.65's default rule: Shijhon noted it at startup."""
    library = world.nd.native("GET", "library/1").json()
    assert library["pidAlbum"] == ""
    config = world.nd.native("GET", "config/").json()
    assert config["config"]["PID"]["Album"] == DEFAULT_RULE
    grouping = world.services.grouping
    assert grouping is not None
    assert world.server.call(grouping.recorded) == DEFAULT_RULE
    assert health(world, "following") == "following"


def test_a_changed_grouping_pauses_additions_until_it_is_kept(
    world: DeliveryWorld, admin: Browser
) -> None:
    grouping = world.services.grouping
    assert grouping is not None
    try:
        set_grouping(world.nd, PREVIOUS_RULE)
        release = catalog_release("grouping-paused", "Paused Album", "Invented Paused", 2)
        with pytest.raises(MaterializeError, match="album grouping changed"):
            world.materialize(release)
        assert world.placeholder_rows() == 0
        assert health(world, "changed") == "changed"
        page = admin.get("diagnostics").text
        assert "Additions paused" in page and "Album grouping" in page
        assert "Keep the new grouping" in page
        # Set back: additions go on, nothing to confirm.
        set_grouping(world.nd, "")
        assert world.server.call(grouping.adding_refused) is None
        # Changed again and kept on Diagnostics: noted, additions go on.
        set_grouping(world.nd, PREVIOUS_RULE)
        assert world.server.call(grouping.adding_refused) is not None
        # A page shown before the grouping changed again keeps nothing.
        stale = admin.form("diagnostics", "grouping/keep")
        assert stale["rule"] == PREVIOUS_RULE
        set_grouping(world.nd, "albumartistid,album")
        assert admin.post("grouping/keep", stale).status_code == 303
        assert world.server.call(grouping.recorded) == DEFAULT_RULE
        set_grouping(world.nd, PREVIOUS_RULE)
        assert admin.submit("diagnostics", {}, action="grouping/keep").status_code == 303
        assert world.server.call(grouping.recorded) == PREVIOUS_RULE
        assert health(world, "following") == "following"
        assert "Keep the new grouping" not in admin.get("diagnostics").text
        result = world.materialize(release)
        assert len(result.created) == 2
    finally:
        set_grouping(world.nd, "")
        world.server.call(lambda: grouping.accept("tests", DEFAULT_RULE))


def test_grouped_by_folder_owned_albums_are_not_completed(
    world: DeliveryWorld, tmp_path: Path
) -> None:
    """Placeholders live in their own folder: under a rule with ``folder`` they never join
    an owned album, so a fill is refused with the reason, while a catalog album is still
    added as an album of its own."""
    grouping = world.services.grouping
    assert grouping is not None
    try:
        set_grouping(world.nd, "folder")
        world.server.call(lambda: grouping.accept("tests", "folder"))
        assert health(world, "by folder") == "by folder"
        album_id = owned_album_id(world)
        fill = catalog_release("grouping-fill", OWNED.title, OWNED.artist, 3)
        with pytest.raises(MaterializeError, match="by folder"):
            world.materialize(fill, owned_album_id=album_id)
        own = catalog_release("grouping-own", "Folder Album", "Invented Folder", 2)
        assert len(world.materialize(own).created) == 2
    finally:
        set_grouping(world.nd, "")
        world.server.call(lambda: grouping.accept("tests", DEFAULT_RULE))


def test_a_grouping_that_cannot_be_read_pauses_additions(
    navidrome_factory: NavidromeFactory, tmp_path: Path
) -> None:
    """A new library (no grouping of its own) behind a Navidrome that hides its
    configuration: the global grouping, which may be any, is not guessed. Nothing is added
    until the library has its own grouping (or the configuration is shown)."""
    from shijhon.navidrome.checks import PlaceholderWrites

    nd = navidrome_factory({"ND_DEVUISHOWCONFIG": "false"})
    with delivery_world(nd, tmp_path / "hidden") as w:
        writes = w.services.engine.writes_refused
        assert writes is not None
        gate: PlaceholderWrites = writes.__self__  # type: ignore[attr-defined]
        gate.stated = "never"  # (PurgeMissing as stated in Shijhon's configuration)
        release = catalog_release("grouping-hidden", "Hidden Album", "Invented Hidden", 2)
        with pytest.raises(MaterializeError, match="DevUIShowConfig is off"):
            w.materialize(release)
        assert health(w, "not shown") == "not shown"
        grouping = w.services.grouping
        assert grouping is not None and w.server.call(grouping.recorded) is None
        set_grouping(nd, DEFAULT_RULE)
        assert len(w.materialize(release).created) == 2
        assert w.server.call(grouping.recorded) == DEFAULT_RULE

"""Collection's "Search catalog": every account finds catalog albums on the dashboard,
sees an album's songs, and adds it to its own library through the engine agents add with -
once per form, within the daily cap, with the outcome said."""

from __future__ import annotations

import html
import re
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest

from shijhon.catalog.base import PartialReleases, SearchResults
from shijhon.catalog.model import (
    CatalogArtist,
    CatalogRef,
    CatalogRelease,
    CatalogTrack,
    ReleaseKind,
)
from shijhon.playlists.model import PlaylistError, UpstreamUnavailable
from tests.conftest import NavidromeFactory
from tests.harness.collection import prepare_collection
from tests.harness.dashboard import PATH, Browser, forms
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.navidrome import ADMIN_PASSWORD, ADMIN_USER
from tests.harness.replay import Replay
from tests.harness.subsonic import SubsonicClient

LISTENER, LISTENER_PASSWORD = "listener", "listener-password-for-tests"
OTHER, OTHER_PASSWORD = "other", "other-password-for-tests"
WILD = "sh.al.demo.900000133"  # "wild stones", found by "northern horizon"
IRON = "sh.al.demo.900000296"  # "Iron Wolves", found by "paper circuits"
SALT = "sh.al.demo.900000203"  # "Salt 2", found by "restless islands"


@pytest.fixture(scope="module")
def world(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[DeliveryWorld]:
    nd = navidrome_factory()
    users = {
        name: nd.create_user(name, pw)
        for name, pw in ((LISTENER, LISTENER_PASSWORD), (OTHER, OTHER_PASSWORD))
    }
    replay = Replay()
    with delivery_world(
        nd,
        tmp_path_factory.mktemp("catalog-search"),
        catalog=replay.catalog(),
        catalog_settings={"user_releases_per_day": 2},
        warm_ahead_depth=0,
    ) as w:
        w.app.dashboard.attempts.limit = 10_000
        w.replay = replay  # type: ignore[attr-defined]
        w.users = users  # type: ignore[attr-defined]
        prepare_collection(nd, w.server)
        yield w


@pytest.fixture
def listener(world: DeliveryWorld) -> Iterator[Browser]:
    browser = Browser(world.server.base_url)
    assert browser.sign_in(LISTENER, LISTENER_PASSWORD).status_code == 303
    yield browser
    browser.close()


def call(world: DeliveryWorld, work: Any) -> Any:
    return world.server.call(work)


def requests_of(world: DeliveryWorld) -> list[dict[str, Any]]:
    rows = call(
        world,
        lambda: world.services.store.fetchall(
            "SELECT id, owner, creator, state, items FROM library_additions ORDER BY created"
        ),
    )
    return [dict(row) for row in rows]


def releases(world: DeliveryWorld) -> list[str]:
    rows = call(world, lambda: world.services.store.fetchall("SELECT ref FROM releases"))
    return sorted(row["ref"] for row in rows)


def text(page: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", page)))


def add(browser: Browser, term: str, album: str, **changes: str) -> Any:
    page = browser.get(f"collection/catalog?q={term}&album={album}")
    assert page.status_code == 200, page.text
    form = forms(page.text)[f"{PATH}/collection/catalog/add"]
    assert form["album_id"] == album and len(form["key"]) == 32
    return browser.post("collection/catalog/add", {**form, **changes})


def test_a_listener_finds_an_album_sees_its_songs_and_adds_it(
    world: DeliveryWorld, listener: Browser
) -> None:
    # A distinct action on the Collection page, for an account that is no administrator.
    collection = listener.get("collection").text
    assert f'<a class="btn" href="{PATH}/collection/catalog">Search catalog</a>' in collection
    start = listener.get("collection/catalog").text
    assert "Search for a song, album or artist" in start
    found = listener.get("collection/catalog?q=northern+horizon").text
    assert f'href="{PATH}/collection/catalog?q=northern+horizon&amp;album={WILD}"' in found
    assert "wild stones" in found and "Jonah Fairbanks" in found
    # The album's songs, before anything is added.
    opened = listener.get(f"collection/catalog?q=northern+horizon&album={WILD}").text
    assert '<h2 id="album-title">wild stones</h2>' in opened
    assert "Jonah Fairbanks · Album" in text(opened) and "· 9 songs ·" in text(opened)
    assert opened.count('<td class="num">') == 18  # a number and a length for each song
    assert ">Add to my library</button>" in opened
    assert releases(world) == [] and requests_of(world) == []

    added = add(listener, "northern horizon", WILD)
    assert added.status_code == 303, added.text
    where = added.headers["location"]
    assert where.startswith(f"{PATH}/collection/catalog?q=northern+horizon&album={WILD}&added=")
    done = listener.get(where).text
    assert "wild stones by Jonah Fairbanks: Added to your library." in text(done)
    assert "Your app shows it after its next sync with the server." in done
    assert ">Add to my library</button>" not in done
    # It went through the engine as the account's own request, and is the account's.
    (request,) = requests_of(world)
    assert (request["owner"], request["creator"], request["state"]) == (
        world.users[LISTENER],  # type: ignore[attr-defined]
        "",
        "finished",
    )
    assert releases(world) == ["demo:900000133"]
    mine = SubsonicClient(world.server.base_url, LISTENER, LISTENER_PASSWORD)
    album = mine.ok("getAlbum", [("id", WILD)])["album"]
    assert len(album["song"]) == 9 and not album["song"][0]["id"].startswith("sh.")
    # Another account cannot read the outcome, and neither can a made-up one be read.
    admin = Browser(world.server.base_url)
    try:
        assert admin.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
        assert 'id="catalog-added"' not in admin.get(where).text
    finally:
        admin.close()
    assert 'id="catalog-added"' not in listener.get(where.rsplit("=", 1)[0] + "=nothing").text


def test_a_form_sent_twice_adds_once_and_the_daily_cap_is_kept(
    world: DeliveryWorld, listener: Browser
) -> None:
    before = len(requests_of(world))
    # One more release today, whatever this account added before.
    cap, owner = world.services.daily_cap, world.users[LISTENER]  # type: ignore[attr-defined]
    assert cap is not None
    used = call(world, lambda: cap.standing(owner)).used
    cap.limit = used + 1
    page = listener.get(f"collection/catalog?q=paper+circuits&album={IRON}")
    form = forms(page.text)[f"{PATH}/collection/catalog/add"]
    first = listener.post("collection/catalog/add", form)
    second = listener.post("collection/catalog/add", form)  # the same form, sent again
    assert first.status_code == second.status_code == 303
    assert first.headers["location"] == second.headers["location"]
    assert len(requests_of(world)) == before + 1
    assert "demo:900000296" in releases(world)
    # The same key with another album is refused, nothing added.
    other = listener.post("collection/catalog/add", {**form, "album_id": SALT})
    assert other.status_code == 409
    assert "This request key was already used with different input." not in other.text
    assert len(requests_of(world)) == before + 1
    # The account added its releases of the day: the next is not added, and says why.
    capped = add(listener, "restless islands", SALT)
    assert capped.status_code == 303
    said = text(listener.get(capped.headers["location"]).text)
    assert "Added to your library." not in said and "24 hours" in said
    assert "demo:900000203" not in releases(world)
    assert f"You have added {used + 1} of the {used + 1} catalog releases" in said
    # An album that is in the server's library joins another account's library too.
    other_account = Browser(world.server.base_url)
    try:
        assert other_account.sign_in(OTHER, OTHER_PASSWORD).status_code == 303
        opened = other_account.get(f"collection/catalog?q=paper+circuits&album={IRON}").text
        assert "This album is in the server's library. Adding it puts it into yours." in opened
        joined = add(other_account, "paper circuits", IRON)
        said = text(other_account.get(joined.headers["location"]).text)
        assert "It was in the library already, and is in yours now." in said
    finally:
        other_account.close()


def test_what_cannot_be_added_is_refused_plainly(world: DeliveryWorld, listener: Browser) -> None:
    before = requests_of(world)
    csrf = listener.csrf()
    key = "k" * 32
    for album in ("sh.al.other.123", "sh.ar.demo.900000133", "nonsense", ""):
        refused = listener.post(
            "collection/catalog/add", {"csrf": csrf, "q": "x", "album_id": album, "key": key}
        )
        assert refused.status_code == 400, album
        assert "Open the album from a catalog search on this page." in refused.text
    bad_key = listener.post(
        "collection/catalog/add", {"csrf": csrf, "q": "x", "album_id": SALT, "key": "short"}
    )
    assert bad_key.status_code == 400
    assert (
        listener.post("collection/catalog/add", {"album_id": SALT, "key": key}).status_code == 403
    )
    assert requests_of(world) == before
    missing = listener.get("collection/catalog?q=x&album=sh.al.demo.999999999")
    assert "The catalog has no such item." in missing.text
    anonymous = Browser(world.server.base_url)
    try:
        assert anonymous.get("collection/catalog").status_code == 303
    finally:
        anonymous.close()


DEEP = "sh.al.demo.900000117"  # "CRIMSON.", found by "bright canyon"


def test_artist_links_distinguish_namesakes_and_songs_open_their_exact_album(
    world: DeliveryWorld, listener: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    adder = world.services.library_additions
    assert adder
    catalog, _ = adder.catalog()
    before = requests_of(world)
    name = "Amber Timetable"
    artists = tuple(CatalogArtist(CatalogRef("demo", i), name) for i in ("31", "32"))
    cards = tuple(
        CatalogRelease(CatalogRef("demo", str(i)), title, name, kind, "2024")
        for i, (title, kind) in enumerate(
            [
                ("Windows", ReleaseKind.ALBUM),
                ("Moon", ReleaseKind.EP),
                ("Chimes", ReleaseKind.SINGLE),
            ]
        )
    )
    song = CatalogTrack(
        CatalogRef("demo", "64"), "Light", name, 180000, album=cards[0].ref, album_title="Windows"
    )
    search = AsyncMock(return_value=SearchResults(artists=artists, songs=(song,)))
    releases = AsyncMock(return_value=cards)
    top = AsyncMock(return_value=(song,))
    monkeypatch.setattr(catalog, "search", search)
    monkeypatch.setattr(catalog, "artist", AsyncMock(return_value=artists[1]))
    monkeypatch.setattr(catalog, "artist_releases", releases)
    monkeypatch.setattr(catalog, "top_songs", top)
    monkeypatch.setattr(catalog, "album", AsyncMock(return_value=cards[0]))
    results = listener.get("collection/catalog?q=amber").text
    assert 'q=amber&amp;album=sh.al.demo.0"' in results
    for ident in ("31", "32"):
        assert f'q=amber&amp;artist=sh.ar.demo.{ident}"' in results
    url = "collection/catalog?q=amber&artist=sh.ar.demo.32"
    artist = listener.get(url).text
    search.assert_awaited_once()
    releases.assert_awaited_once_with("32")
    top.assert_awaited_once_with("32", 5)
    assert all(f">{title}</h2>" in artist for title in ("Albums", "EPs", "Singles", "Top songs"))
    assert "Play Light by Amber Timetable" in artist and "Always follow" not in artist
    album = url + "&offset=0&album=sh.al.demo.0"
    assert html.unescape(artist).count(f'href="{PATH}/{album}"') == 2
    page = listener.get(album).text
    assert f'href="{PATH}/{url}&offset=0">Back to the artist' in html.unescape(page)
    assert forms(page)[f"{PATH}/collection/catalog/add"]["artist"] == "sh.ar.demo.32"
    releases.return_value = PartialReleases(cards)
    partial = listener.get(url).text
    assert "only list some releases" in partial and "Windows" in partial
    assert "Choose an artist" in listener.get("collection/catalog?artist=sh.ar.other.32").text
    assert requests_of(world) == before


def test_a_session_ended_before_the_request_is_accepted_adds_nothing(
    world: DeliveryWorld, listener: Browser
) -> None:
    """A sign-in elsewhere (a password change) ends this session after the form was
    checked. The request takes up nothing of the newer saved sign-in: not when the saved
    sign-in is read, and not when the request would be accepted."""
    dashboard, store = world.app.dashboard, world.services.store
    playlists, adder = world.services.playlists, world.services.library_additions
    assert playlists is not None and adder is not None
    cap = world.services.daily_cap
    assert cap is not None
    cap.limit = 100
    before = requests_of(world)
    page = listener.get(f"collection/catalog?q=bright+canyon&album={DEEP}")
    form = forms(page.text)[f"{PATH}/collection/catalog/add"]

    async def end(session: Any) -> None:
        await store.execute(
            "DELETE FROM dashboard_sessions WHERE token_hash = ?", [session.token_hash]
        )

    # Ended right after the form's check, before the saved sign-in is read.
    checked = dashboard._checked_form

    async def then_ended(request: Any, session: Any, reader: Any = None) -> dict[str, str]:
        found = await checked(request, session, reader)
        await end(session)
        return found

    dashboard._checked_form = then_ended  # type: ignore[method-assign]
    try:
        refused = listener.post("collection/catalog/add", form)
    finally:
        dashboard._checked_form = checked  # type: ignore[method-assign]
    assert refused.status_code == 303 and refused.headers["location"] == f"{PATH}/sign-in"
    assert requests_of(world) == before and "demo:900000117" not in releases(world)

    # Ended after the saved sign-in was read and checked, before the request is accepted.
    assert listener.sign_in(LISTENER, LISTENER_PASSWORD).status_code == 303
    page = listener.get(f"collection/catalog?q=bright+canyon&album={DEEP}")
    form = forms(page.text)[f"{PATH}/collection/catalog/add"]
    connection = playlists.connection

    async def read_then_ended(owner: str, **kwargs: Any) -> Any:
        found = await connection(owner, **kwargs)
        await store.execute("DELETE FROM dashboard_sessions")
        return found

    playlists.connection = read_then_ended  # type: ignore[method-assign]
    try:
        refused = listener.post("collection/catalog/add", form)
    finally:
        playlists.connection = connection  # type: ignore[method-assign]
    assert refused.status_code == 303 and refused.headers["location"] == f"{PATH}/sign-in"
    assert requests_of(world) == before and "demo:900000117" not in releases(world)
    # Signed in again, the same form adds the album: nothing was half accepted.
    assert listener.sign_in(LISTENER, LISTENER_PASSWORD).status_code == 303
    page = listener.get(f"collection/catalog?q=bright+canyon&album={DEEP}")
    added = listener.post(
        "collection/catalog/add", forms(page.text)[f"{PATH}/collection/catalog/add"]
    )
    assert added.status_code == 303 and "added=" in added.headers["location"]
    assert "demo:900000117" in releases(world)

    # How it went is the account's own record: shown with the catalog down, and read again
    # by the progress script without asking the catalog anything.
    where = added.headers["location"]
    replay = world.replay  # type: ignore[attr-defined]
    ident = where.rsplit("added=", 1)[1]
    gone = listener.get(f"collection/catalog?album=sh.al.demo.999999999&added={ident}")
    assert "The catalog has no such item." in gone.text  # (the album cannot be opened)
    assert "Added to your library." in text(gone.text)
    asked = len(replay.log)
    poll = listener.get(where + "&part=progress")
    assert "Added to your library." in text(poll.text) and len(replay.log) == asked
    # An opened album is not searched for again.
    asked = [line for line in replay.log if line.startswith("search")]
    listener.get(f"collection/catalog?q=bright+canyon&album={DEEP}")
    assert [line for line in replay.log if line.startswith("search")] == asked


def test_navidrome_not_answering_is_told_apart_from_a_missing_sign_in(
    world: DeliveryWorld, listener: Browser
) -> None:
    playlists = world.services.playlists
    assert playlists is not None
    before = requests_of(world)
    page = listener.get(f"collection/catalog?q=restless+islands&album={SALT}")
    form = forms(page.text)[f"{PATH}/collection/catalog/add"]
    connection = playlists.connection
    for error, status, words in (
        (UpstreamUnavailable("down"), 503, "Navidrome did not answer"),
        (PlaylistError("none saved"), 400, "Shijhon has no saved sign-in for your account"),
    ):

        async def failing(owner: str, error: Exception = error, **kwargs: Any) -> Any:
            raise error

        playlists.connection = failing  # type: ignore[method-assign]
        try:
            refused = listener.post("collection/catalog/add", form)
        finally:
            playlists.connection = connection  # type: ignore[method-assign]
        assert refused.status_code == status and words in refused.text
    assert requests_of(world) == before

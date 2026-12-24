"""Suite S - the catalog of an add-on: ``[catalog] kind = "addon"`` through the
Subsonic API, in JSON and XML, against a real Navidrome.

The add-on is the fake one with the harness's invented catalog (IDs that need
translating, ``lib:...``), next to a second, audio-only add-on. Shown: a search, an album,
artist pages (the add-on's own artist items and artists credited by name) and top songs as
catalog entries; a commit of a song whose album the add-on names by title only; a play of
a catalog song from the same add-on and from another; catalog requests at the add-on's
request limit, with its lookups; an add-on that fails, answers slowly or says "too many
requests" (the library answers, nothing fails loudly); an add-on without a catalog
(refused, with the reason); covers (public addresses only); credentials first.
"""

from __future__ import annotations

import html
import json
import math
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import anyio
import httpx
import pytest

from shijhon.catalog.addon import NO_CATALOG, AddonCatalog
from shijhon.catalog.cache import CachedCatalog
from shijhon.delivery.addon import _NO_KINDS, addon_key, tagged
from shijhon.delivery.pacing import Limits
from shijhon.views import radio as radio_module
from shijhon.views.discographies import STALE_REMAKE_SECONDS
from tests.acceptance.test_J_contract import problems
from tests.acceptance.test_J_xml import both
from tests.conftest import NavidromeFactory
from tests.harness.addon_catalog import FakeCatalog
from tests.harness.collection import prepare_collection, select_catalog
from tests.harness.dashboard import Browser
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.fake_addon import FakeAddon, FakeTrack
from tests.harness.fake_listenbrainz import FakeListenBrainz
from tests.harness.library import Album, Track, write_album
from tests.harness.logs import collected
from tests.harness.navidrome import ADMIN_PASSWORD, ADMIN_USER
from tests.harness.subsonic import SubsonicClient

NAME = "Fake"
KEY = addon_key(NAME)
SERVICE = "test.fake.fake"  # the fake add-on's manifest ID
HOST = {"host": "music.test"}
# The library has one album of an artist the add-on's catalog has too.
OWNED = Album("Odile Brandt", "Early Rooms", (Track("First Room", 1), Track("Second Room", 2)))
CATALOG = ("search", "album", "artist")
API = ("manifest", "resolve-isrc", "resolve", "stream", "availability", *CATALOG)


def ident(kind: str, own: str, tag: str = "") -> str:
    """The ID clients see for the add-on's item ``own`` ("lib:" before it; ``tag``: "i" for
    an artist): the catalog's key, the service's tag, and the add-on's own ID."""
    return f"sh.{kind}.{KEY}.{tag}{tagged(SERVICE, 'lib:' + own)}"


@pytest.fixture(scope="module")
def held() -> FakeCatalog:
    return FakeCatalog("plain", prefix="lib:")


@pytest.fixture(scope="module")
def world(
    navidrome_factory: NavidromeFactory,
    tmp_path_factory: pytest.TempPathFactory,
    held: FakeCatalog,
) -> Iterator[DeliveryWorld]:
    nd = navidrome_factory()
    write_album(nd.music, OWNED)
    nd.scan(full=True)
    with delivery_world(
        nd,
        tmp_path_factory.mktemp("addon-catalog"),
        catalog_settings={"kind": "addon", "addon": NAME},
        warm_ahead_depth=0,
    ) as w:
        main = w.addon(NAME, catalog=held)
        # Its covers are at its own address: on this machine, where no cover is fetched from.
        held.images = f"{main.base_url}/img"
        w.add_source(main)
        w.add_source(w.addon("Other"))
        prepare_collection(nd, w.server)
        yield w


@pytest.fixture
def main(world: DeliveryWorld) -> FakeAddon:
    return world.addons[0]


@pytest.fixture
def other(world: DeliveryWorld) -> FakeAddon:
    return world.addons[1]


@pytest.fixture
def client(world: DeliveryWorld) -> Iterator[SubsonicClient]:
    c = world.client(headers=HOST, client="AddonCatalog")
    yield c
    c.close()


def added(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [e for e in entries if str(e.get("id", "")).startswith("sh.")]


def forget(world: DeliveryWorld) -> None:
    """The catalog's answers kept so far are dropped: the next view asks the add-on (the
    tests run in any order, and each counts its own requests)."""
    catalog = world.services.catalog
    assert isinstance(catalog, CachedCatalog)
    inner = catalog.inner
    assert isinstance(inner, AddonCatalog)

    async def clear() -> None:
        for kept in (catalog.search, catalog.album, catalog.artist,
                     catalog.artist_releases, catalog.top_songs,
                     inner._found, inner._page):  # fmt: skip
            kept.cache_clear()  # type: ignore[attr-defined]
        inner._whole.clear()
        inner._songs.clear()
        inner._artists.clear()

    world.server.call(clear)


def asked(addon: FakeAddon, *endpoints: str) -> list[str]:
    """The catalog requests the add-on got: "search <term>", "album <id>"."""
    return [
        f"{r['endpoint']} {r['term'] or r['key']}"
        for r in addon.requests()
        if r["endpoint"] in (endpoints or CATALOG)
    ]


# --- views --------------------------------------------------------------------------------------


def test_a_search_adds_the_add_on_s_catalog(
    world: DeliveryWorld, client: SubsonicClient, main: FakeAddon
) -> None:
    forget(world)
    main.clear()
    answer, _ = both(client, "search3", {"query": "venn"})
    found = answer["searchResult3"]
    artists, albums, songs = (added(found.get(k, [])) for k in ("artist", "album", "song"))
    assert [(a["id"], a["name"]) for a in artists] == [(ident("ar", "ar1", "i"), "Mara Venn")]
    assert {a["id"]: a["name"] for a in albums} == {
        ident("al", "al1"): "Glass Rivers",
        ident("al", "al2"): "Low Tide - Single",
    }
    by_title = {s["title"]: s for s in songs}
    assert by_title["Salt Meadow"]["id"] == ident("tr", "t102")
    assert (
        by_title["Salt Meadow"]["isrc"] == ["ZZSHA0000102"] and by_title["Slow Thaw"]["isrc"] == []
    )
    assert by_title["Salt Meadow"]["duration"] == 5 and by_title["Salt Meadow"]["album"]
    # Entries decode like Navidrome's. A song of a search has no album ID - the add-on
    # names its album by title only - and its own cover.
    for kind, entries in (("artist", artists), ("album", albums), ("song", songs)):
        assert [p for e in entries for p in problems(kind, e)] == []
    assert all("albumId" not in s and s["coverArt"] == f"mf-{s['id']}" for s in songs)
    single = next(a for a in albums if a["name"].startswith("Low Tide"))
    assert single["releaseTypes"] == ["single"] and single["songCount"] == 1
    # The library's artist of the same name is the library's.
    brandt = both(client, "search3", {"query": "brandt"})[0]["searchResult3"]
    assert [a["name"] for a in brandt["artist"]] == ["Odile Brandt"]
    assert not added(brandt["artist"]) and added(brandt["album"])
    assert asked(main) == ["search venn", "search brandt"]  # one request a search


def test_an_album_opens_with_its_tracks_in_the_add_on_s_order(
    world: DeliveryWorld, client: SubsonicClient, main: FakeAddon
) -> None:
    forget(world)
    main.clear()
    album_id = ident("al", "al1")
    answer, _ = both(client, "getAlbum", {"id": album_id})
    album = answer["album"]
    assert album["name"] == "Glass Rivers" and album["year"] == 2019 and album["songCount"] == 4
    assert [(s["discNumber"], s["track"], s["title"]) for s in album["song"]] == [
        (1, 1, "Glass Rivers"),
        (1, 2, "Salt Meadow"),
        (1, 3, "Harbor Lights"),
        (1, 4, "Slow Thaw"),
    ]
    assert all(s["albumId"] == album_id and s["parent"] == album_id for s in album["song"])
    assert problems("album", album) == []
    featured = album["song"][2]
    assert [p["name"] for p in featured["artists"]] == ["Mara Venn", "Odile Brandt"]
    song, _ = both(client, "getSong", {"id": album["song"][1]["id"]})
    assert song["song"]["title"] == "Salt Meadow" and song["song"]["albumId"] == album_id
    directory, _ = both(client, "getMusicDirectory", {"id": album_id})
    assert [c["title"] for c in directory["directory"]["child"]] == [
        s["title"] for s in album["song"]
    ]
    assert asked(main) == ["album lib:al1"]  # one request, however it is looked at


def test_artist_pages_by_the_add_on_s_item_and_by_a_credited_name(
    world: DeliveryWorld, client: SubsonicClient, main: FakeAddon
) -> None:
    forget(world)
    main.clear()
    answer, _ = both(client, "getArtist", {"id": ident("ar", "ar1", "i")})
    page = answer["artist"]
    assert page["name"] == "Mara Venn" and problems("artist", page) == []
    assert [a["name"] for a in page["album"]] == ["Glass Rivers", "Low Tide - Single"]
    # One request for the page - none when its discography was saved by an earlier view.
    assert asked(main) in (["artist lib:ar1"], [])
    # Every artist ID an album hands out opens - an artist credited by name too.
    album = client.ok("getAlbum", {"id": ident("al", "al1")})["album"]
    ids = {album["artistId"], *(p["id"] for s in album["song"] for p in s["artists"])}
    names = {client.ok("getArtist", {"id": i})["artist"]["name"] for i in sorted(ids)}
    assert names == {"Mara Venn", "Odile Brandt"}
    assert any(f".{KEY}.n" in i for i in ids)  # (by name)
    # The library's artist: its own page, with the catalog's albums it lacks.
    native = next(i for i in ids if not i.startswith("sh."))
    page = both(client, "getArtist", {"id": native})[0]["artist"]
    assert page["name"] == "Odile Brandt"
    assert [a["name"] for a in added(page["album"])] == ["North Window"]


def test_top_songs_are_the_artist_answer_s(client: SubsonicClient) -> None:
    answer, _ = both(client, "getTopSongs", {"artist": "Mara Venn", "count": 3})
    songs = answer["topSongs"]["song"]
    assert [s["title"] for s in songs] == ["Salt Meadow", "Glass Rivers", "Low Tide"]
    assert all(s["id"].startswith(f"sh.tr.{KEY}.") for s in songs)


# --- commits and plays ----------------------------------------------------------------------------


def test_a_song_of_a_search_is_added_with_its_album(
    world: DeliveryWorld, client: SubsonicClient, main: FakeAddon
) -> None:
    """The add-on names a song's album by title only: adding the song looks the album up
    (a search, then the album of that title that lists the song)."""
    forget(world)
    found = client.ok("search3", {"query": "kite season"})["searchResult3"]
    (song,) = added(found["song"])
    assert "albumId" not in song and song["album"] == "Paper Lanterns"
    rows = world.placeholder_rows()
    main.clear()
    client.ok("star", {"id": song["id"]})
    starred = world.nd.client().ok("getStarred2")["starred2"]["song"]
    mine = [s for s in starred if s["title"] == "Kite Season"]
    assert [(s["album"], s["artist"]) for s in mine] == [("Paper Lanterns", "Ines Calder")]
    native = world.nd.client().ok("getAlbum", {"id": mine[0]["albumId"]})["album"]
    assert [(s["track"], s["title"]) for s in native["song"]] == [
        (1, "Paper Lanterns"),
        (2, "Kite Season"),
        (3, "Wax and Wire"),
    ]
    assert asked(main) == ["search Paper Lanterns Ines Calder", "album lib:al5"]
    assert world.placeholder_rows() == rows + 3
    select_catalog(
        world.nd,
        world.server,
        [f"{KEY}:{tagged(SERVICE, 'lib:' + own)}" for own in ("t501", "t502", "t503")],
    )
    # From here on the song is the library's, by either ID.
    again = client.ok("search3", {"query": "kite season"})["searchResult3"]["song"]
    assert [s["id"] for s in again] == [mine[0]["id"]]
    client.ok("star", {"id": song["id"]})  # (again: nothing more is written)
    assert world.placeholder_rows() == rows + 3


def test_an_album_not_read_in_full_is_added_as_far_as_it_was_read(
    world: DeliveryWorld, client: SubsonicClient, held: FakeCatalog
) -> None:
    """One track of the album has no length: the album is short of it. Added to the
    library, it has the tracks that were read, at their places in the add-on's list, and
    its files name the catalog's own number of tracks - the album is not called whole.
    Once the add-on lists the track with a length, adding that song puts it in its place."""
    forget(world)
    whole = held.album(held.id("al12")) or {}
    first, second, third = whole["tracks"]
    short = {**whole, "tracks": [first, {**second, "duration": None}, third]}
    held.answers[f"album/{held.id('al12')}"] = short
    try:
        album = client.ok("getAlbum", {"id": ident("al", "al12")})["album"]
        assert [s["title"] for s in album["song"]] == ["First Ferry", "Last Ferry"]
        client.ok("star", {"id": album["song"][0]["id"]})

        async def totals() -> set[str]:
            rows = await world.services.store.fetchall(
                "SELECT tags FROM placeholders WHERE release_ref = ?",
                [f"{KEY}:{tagged(SERVICE, 'lib:al12')}"],
            )
            return {json.loads(row["tags"])["tracktotal"][0] for row in rows}

        assert world.server.call(totals) == {"3"}  # of three, although two are there
        starred = world.nd.client().ok("getStarred2")["starred2"]["song"]
        native = next(s["albumId"] for s in starred if s["title"] == "First Ferry")
        songs = world.nd.client().ok("getAlbum", {"id": native})["album"]["song"]
        assert [(s["track"], s["title"]) for s in songs] == [(1, "First Ferry"), (3, "Last Ferry")]
    finally:
        del held.answers[f"album/{held.id('al12')}"]
    # The add-on lists the track now: found in a search and added, it joins the album.
    forget(world)
    (song,) = added(client.ok("search3", {"query": "counting gulls"})["searchResult3"]["song"])
    client.ok("star", {"id": song["id"]})
    songs = world.nd.client().ok("getAlbum", {"id": native})["album"]["song"]
    assert [(s["track"], s["title"]) for s in songs] == [
        (1, "First Ferry"),
        (2, "Counting Gulls"),
        (3, "Last Ferry"),
    ]


def test_a_song_whose_album_is_not_found_is_not_added(
    world: DeliveryWorld, client: SubsonicClient, held: FakeCatalog
) -> None:
    """No album of the title the song names lists it: an error, and nothing is written."""
    stray = {"id": "lib:t900", "title": "Stray", "artist": "Mara Venn", "duration": 3}
    held.answers["search"] = {"tracks": [{**stray, "album": "Low Tide - Single"}]}
    try:
        (song,) = added(client.ok("search3", {"query": "stray"})["searchResult3"]["song"])
        del held.answers["search"]
        rows = world.placeholder_rows()
        assert client.error_code("star", {"id": song["id"]}) == 70
        assert world.placeholder_rows() == rows
    finally:
        held.answers.pop("search", None)


def test_a_catalog_song_plays_from_its_own_add_on_by_its_id_and_from_another(
    world: DeliveryWorld, client: SubsonicClient, main: FakeAddon, other: FakeAddon
) -> None:
    """A song of the add-on's catalog carries that add-on's track ID: asked for by it,
    without a lookup - also a song without an ISRC, which no lookup would find. Other
    add-ons are found as always; when the ID is gone there, the song is looked up."""
    forget(world)
    own_audio, bare, others = world.audio("own"), world.audio("bare"), world.audio("others")
    main.add(FakeTrack(isrc="ZZSHA0000102", audio=own_audio, track_id="lib:t102"))
    main.add(FakeTrack(isrc="no-isrc-t104", audio=bare, track_id="lib:t104"))
    other.add(FakeTrack(isrc="ZZSHA0000103", audio=others))  # the first add-on lacks it
    client.ok("search3", {"query": "glass rivers"})
    rows = world.placeholder_rows()
    main.clear()
    other.clear()
    played = client.request("stream", {"id": ident("tr", "t102")})
    assert played.status_code == 200
    assert played.content == world.catalog_play(played, ident("tr", "t102"), own_audio)
    played = client.request("stream", {"id": ident("tr", "t104")})  # "Slow Thaw": no ISRC
    assert played.status_code == 200
    assert played.content == world.catalog_play(played, ident("tr", "t104"), bare)
    assert [r["key"] for r in main.requests("stream")] == ["lib:t102", "lib:t104"]
    assert main.requests("resolve-isrc") == [] and other.requests() == []  # no lookup
    played = client.request("stream", {"id": ident("tr", "t103")})
    assert played.status_code == 200
    assert played.content == world.catalog_play(played, ident("tr", "t103"), others)
    # Its own ID was asked for first, then - not there - the recording was looked up.
    assert [r["key"] for r in main.requests("stream")][2:] == ["lib:t103"]
    assert [r["isrc"] for r in main.requests("resolve-isrc")] == ["ZZSHA0000103"]
    assert [r["isrc"] for r in other.requests("resolve-isrc")] == ["ZZSHA0000103"]
    assert world.placeholder_rows() == rows  # a plain play commits nothing
    # The add-on has the song under another ID now: found by the lookup, and played.
    moved = world.audio("moved")
    main.add(FakeTrack(isrc="ZZSHA0000101", audio=moved, track_id="moved-101"))
    main.clear()
    played = client.request("stream", {"id": ident("tr", "t101")})
    assert played.status_code == 200
    assert played.content == world.catalog_play(played, ident("tr", "t101"), moved)
    assert [r["key"] for r in main.requests("stream")] == ["lib:t101", "moved-101"]


def test_a_song_in_the_library_still_plays_by_the_add_on_s_own_id(
    world: DeliveryWorld, client: SubsonicClient, main: FakeAddon
) -> None:
    """The placeholder of a song that came from the add-on's catalog keeps its track ID."""
    audio = world.audio("placeholder")
    main.add(FakeTrack(isrc="ZZSHA0000601", audio=audio, track_id="lib:t601"))
    client.ok("star", {"albumId": ident("al", "al6")})  # the single, added by its ID
    album = client.ok("getAlbum", {"id": ident("al", "al6")})["album"]
    (song,) = album["song"]
    assert not song["id"].startswith("sh.") and song["title"] == "Tin Roof"
    main.clear()
    played = client.request("stream", {"id": song["id"]})
    assert played.status_code == 200 and played.content == world.final_form(song["id"], audio)
    assert [r["key"] for r in main.requests("stream")] == ["lib:t601"]
    assert main.requests("resolve-isrc") == []


# --- the add-on's request limit -------------------------------------------------------------------


def test_catalog_requests_and_lookups_share_the_add_on_s_request_limit(
    world: DeliveryWorld, client: SubsonicClient, main: FakeAddon
) -> None:
    """One count for everything Shijhon asks the add-on: three views and a play
    together are sent a few at once, then at the limit's rate."""
    source = world.server.call(world.services.sources.enabled)[0]
    assert source.name == NAME

    def limit(limits: Limits) -> None:
        world.server.call(lambda: world.services.sources.update(source.id, limits=limits))
        world.server.call(world.services.sources.enabled)

    main.add(FakeTrack(isrc="ZZSHA0000201", audio=world.audio("limit"), track_id="lib:t201"))
    client.ok("search3", {"query": "low tide"})
    limit(Limits(4.0, 2, 0))
    try:
        main.clear()
        started = time.monotonic()
        views = [
            ("getAlbum", {"id": ident("al", "al4")}),
            ("getArtist", {"id": ident("ar", "ar3", "i")}),
            ("search3", {"query": "ash and elm"}),
            ("search3", {"query": "harbor lights"}),
        ]
        with ThreadPoolExecutor(8) as pool:
            jobs = [pool.submit(client.request, method, params) for method, params in views]
            play = pool.submit(client.request, "stream", {"id": ident("tr", "t201")})
            assert all(job.result().status_code == 200 for job in jobs)
            assert play.result().status_code == 200
        took = time.monotonic() - started
        times = sorted(r["at"] for r in main.requests() if r["endpoint"] in API)
        assert len(times) >= 5  # the four views and the play's link
        # Two at once, then four a second: never more than six within any second.
        assert max(sum(1 for t in times if first <= t < first + 1.0) for first in times) <= 6
        assert took >= (len(times) - 2) / 4.0 - 0.3
    finally:
        limit(Limits())


# --- failures -------------------------------------------------------------------------------------


def test_an_add_on_that_fails_or_is_slow_leaves_the_library_s_answer(
    world: DeliveryWorld, client: SubsonicClient, main: FakeAddon, held: FakeCatalog
) -> None:
    additions = world.services.additions
    assert additions is not None
    own = world.nd.client().ok("search3", {"query": "room"})["searchResult3"]
    held.status["search"] = 503
    try:
        with collected("shijhon") as lines:
            found = client.ok("search3", {"query": "room"})["searchResult3"]
        assert found == own  # nothing fails loudly: the library's answer
        assert any("catalog lookup unavailable" in line for line in lines)
    finally:
        held.status.clear()
        additions.resting_until = 0.0
    held.delay["search"] = 1.0
    budget, additions.budget = additions.budget, 0.3
    try:
        started = time.monotonic()
        found = client.ok("search3", {"query": "rooms"})["searchResult3"]
        assert time.monotonic() - started < 0.9 and not added(found.get("song", []))
        time.sleep(1.2)  # the slow answer still arrived: the next search has it
        main.clear()
        found = client.ok("search3", {"query": "rooms"})["searchResult3"]
        assert [s["title"] for s in added(found["song"])] == ["Northern Rooms"]
        assert asked(main) == []
    finally:
        held.delay.clear()
        additions.budget = budget
        additions.resting_until = 0.0


def test_an_add_on_that_says_too_many_requests_is_left_alone(
    world: DeliveryWorld, client: SubsonicClient, main: FakeAddon, held: FakeCatalog
) -> None:
    """Its "too many requests" to a catalog request stops its catalog requests and its
    lookups alike, for the time it names."""
    additions = world.services.additions
    assert additions is not None
    main.add(FakeTrack(isrc="ZZSHA0000401", audio=world.audio("alone"), track_id="lib:t401"))
    main.retry_after = "2"
    held.status["search"] = 429
    try:
        found = client.ok("search3", {"query": "northern rooms"})["searchResult3"]
        assert not added(found.get("song", []))
        held.status.clear()
        additions.resting_until = 0.0
        main.clear()
        with collected("shijhon") as lines:
            found = client.ok("search3", {"query": "northern"})["searchResult3"]
        assert not added(found.get("song", [])) and main.requests() == []  # not asked
        assert any("the add-on said to wait" in line for line in lines)
        time.sleep(2.1)
        additions.resting_until = 0.0
        found = client.ok("search3", {"query": "northern"})["searchResult3"]
        assert [s["title"] for s in added(found["song"])] == ["Northern Rooms"]
        # ... and its audio is not asked for either, meanwhile.
        held.status["search"] = 429
        client.ok("search3", {"query": "northern roo"})
        held.status.clear()
        main.clear()
        refused = client.request("stream", {"id": ident("tr", "t401")})
        assert refused.status_code != 200 or b"failed" in refused.content
        assert main.requests() == []
        time.sleep(2.1)
        played = client.request("stream", {"id": ident("tr", "t401")})
        assert played.status_code == 200 and [r["key"] for r in main.requests("stream")] == [
            "lib:t401"
        ]
    finally:
        held.status.clear()
        main.retry_after = "1"
        additions.resting_until = 0.0


def test_an_add_on_without_a_catalog_is_refused_with_the_reason(
    world: DeliveryWorld, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """The add-on named has audio only: searches are the library's, and the log says why."""
    with delivery_world(
        world.nd,
        tmp_path_factory.mktemp("no-catalog"),
        catalog_settings={"kind": "addon", "addon": "Audio only"},
    ) as second:
        prepare_collection(world.nd, second.server)
        plain = second.addon("Audio only")
        second.add_source(plain)
        client = second.client(headers=HOST)
        try:
            own = world.nd.client().ok("search3", {"query": "room"})["searchResult3"]
            with collected("shijhon") as lines:
                assert client.ok("search3", {"query": "room"})["searchResult3"] == own
            assert any(NO_CATALOG in line for line in lines)
            assert {r["endpoint"] for r in plain.requests()} == {"manifest"}  # never asked
            album = f"sh.al.{addon_key('Audio only')}.{tagged('any', 'x')}"
            code = client.error_code("getAlbum", {"id": album})
            assert code == 0
        finally:
            client.close()


def test_the_dashboard_names_the_add_on_and_checks_it(
    world: DeliveryWorld, main: FakeAddon, held: FakeCatalog
) -> None:
    browser = Browser(world.server.base_url)
    try:
        assert browser.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
        diagnostics = html.unescape(browser.get("diagnostics").text)
        assert f"An add-on's catalog: {NAME}" in diagnostics
        page = browser.get("catalog").text
        assert "Answering, checked" in page
        assert f'<option value="addon:{NAME}" selected>{NAME}</option>' in page
        # "Check now" reads the add-on's manifest again; one that lost its catalog says so.
        before = len(main.requests("manifest"))
        main.resources = ("stream", "isrc")
        try:
            assert browser.post("catalog/check", {"csrf": browser.csrf()}).status_code == 303
            assert len(main.requests("manifest")) == before + 1
            assert NO_CATALOG in html.unescape(browser.get("catalog").text)
        finally:
            main.resources = ("stream", "isrc", "search", "catalog")
            browser.post("catalog/check", {"csrf": browser.csrf()})
        assert "Answering, checked" in browser.get("catalog").text
    finally:
        browser.close()


def test_a_renamed_add_on_keeps_its_catalog(
    world: DeliveryWorld, client: SubsonicClient, main: FakeAddon
) -> None:
    """A rename on the dashboard changes the name people see: the catalog setting follows
    it at once (saved, and in use without a restart), and the catalog is the same - its
    IDs, and the add-on's own track IDs, still resolve."""
    browser = Browser(world.server.base_url)
    sources = world.services.sources
    (fake,) = [s for s in world.server.call(sources.stored) if s.name == NAME]
    action = f"addons/{fake.id}/settings"

    def saved() -> dict[str, str]:
        async def read() -> dict[str, str]:
            rows = await world.services.store.fetchall(
                "SELECT key, value FROM saved_settings WHERE section = 'catalog'"
            )
            return {row["key"]: row["value"] for row in rows}

        return world.server.call(read)

    try:
        assert browser.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
        assert browser.form("addons", action)["name"] == NAME
        taken = browser.submit("addons", {"name": "Other"}, action)
        assert taken.status_code == 400 and "Another add-on has this name." in taken.text
        renamed = browser.submit("addons", {"name": "Fake Renamed"}, action)
        assert renamed.status_code == 303
        page = html.unescape(browser.get("addons").text)
        assert "Fake renamed to Fake Renamed." in page and "Restart needed" not in page
        assert saved() == {"addon": '"Fake Renamed"', "(adapter)": '"addon"'}
        (stored,) = [s for s in world.server.call(sources.stored) if s.id == fake.id]
        assert (stored.name, stored.key) == ("Fake Renamed", KEY)
        assert '<option value="addon:Fake Renamed" selected>' in browser.get("catalog").text
        diagnostics = html.unescape(browser.get("diagnostics").text)
        assert "An add-on's catalog: Fake Renamed" in diagnostics
        # The same catalog: its items keep their IDs, and play by the add-on's own ID.
        forget(world)
        found = client.ok("search3", {"query": "glass rivers"})["searchResult3"]
        assert ident("tr", "t102") in [song["id"] for song in found.get("song", [])]
        audio = world.audio("renamed")
        main.add(FakeTrack(isrc="ZZSHA0000102", audio=audio, track_id="lib:t102"))
        main.clear()
        played = client.request("stream", {"id": ident("tr", "t102")})
        assert played.status_code == 200
        assert played.content == world.catalog_play(played, ident("tr", "t102"), audio)
        assert [r["key"] for r in main.requests("stream")] == ["lib:t102"]
        assert main.requests("resolve-isrc") == []
    finally:
        back = browser.submit("addons", {"name": NAME}, action)
        assert back.status_code == 303
        # The configuration file's name again: nothing of it stays saved.
        assert saved() == {}
        browser.close()


# --- covers, credentials --------------------------------------------------------------------------


def test_a_cover_is_fetched_from_public_addresses_only(
    world: DeliveryWorld, client: SubsonicClient, main: FakeAddon
) -> None:
    """The add-on is on this machine and so are its covers: its own reach lets Shijhon ask
    it, and never fetch a cover from there."""
    client.ok("getAlbum", {"id": ident("al", "al1")})
    source = world.server.call(world.services.sources.enabled)[0]
    turns = source.pace.sent
    with collected("shijhon") as lines:
        answer = client.request("getCoverArt", {"id": f"al-{ident('al', 'al1')}", "size": 300})
    assert answer.status_code == 200  # Navidrome's own answer for a cover it lacks
    assert main.requests("image") == []
    assert any("network policy" in line for line in lines)
    assert source.pace.sent == turns  # and no turn at its request limit was spent on it


def test_no_address_the_add_on_names_is_given_to_a_client(
    world: DeliveryWorld, client: SubsonicClient, main: FakeAddon
) -> None:
    """An add-on may name any address for a cover - one inside the network too. Shijhon
    fetches a cover itself, through its checks; no answer hands such an address to an app
    (``artistImageUrl``, the info answers' image fields): the image is its cover art ID."""
    artist, album = ident("ar", "ar1", "i"), ident("al", "al1")
    views = [
        ("search3", {"query": "venn"}),
        ("getArtist", {"id": artist}),
        ("getArtistInfo", {"id": artist}),
        ("getArtistInfo2", {"id": artist}),
        ("getAlbum", {"id": album}),
        ("getAlbumInfo", {"id": album}),
        ("getAlbumInfo2", {"id": album}),
        ("getTopSongs", {"artist": "Mara Venn"}),
    ]
    for fmt in ("json", "xml"):
        for method, params in views:
            answer = client.request(method, {**params, "f": fmt})
            assert answer.status_code == 200, method
            assert "/img/" not in answer.text and "ImageUrl" not in answer.text, (method, fmt)
            assert "#sh=" not in answer.text and "sh%3D" not in answer.text, (method, fmt)
    found = client.ok("search3", {"query": "venn"})["searchResult3"]
    shown = [a for a in found["artist"] if a["name"] == "Mara Venn"]
    assert shown and all(a["coverArt"] == f"ar-{a['id']}" for a in shown)
    page = client.ok("getArtist", {"id": artist})["artist"]
    assert page["coverArt"] == f"ar-{artist}"


def test_no_catalog_request_before_the_credentials_are_checked(
    world: DeliveryWorld, main: FakeAddon
) -> None:
    main.clear()
    stranger = SubsonicClient(world.server.base_url, "admin", "wrong", headers=HOST)
    try:
        assert stranger.error_code("search3", {"query": "salt meadow"}) == 40
        assert stranger.error_code("getAlbum", {"id": ident("al", "al4")}) == 40
        assert stranger.error_code("star", {"id": ident("tr", "t401")}) == 40
    finally:
        stranger.close()
    assert main.requests() == []


# --- a busy add-on and radio ---------------------------------------------------------------------

# A song's radio from ListenBrainz (a caller without a Last.fm key): ten songs listened
# together with Glass Rivers, each a catalog search.
SIMILAR = [
    ("Mara Venn", "Salt Meadow"),
    ("Mara Venn", "Slow Thaw"),
    ("Mara Venn", "Low Tide"),
    ("Odile Brandt", "North Window"),
    ("Odile Brandt", "Ash and Elm"),
    ("Tobin Aske", "Northern Rooms"),
    ("Selma Roe", "First Ferry"),
    ("Selma Roe", "Counting Gulls"),
    ("Selma Roe", "Last Ferry"),
    ("Mara Venn", "Harbor Lights"),
]
# Song radio keeps four tracks by Mara Venn and the first two by Selma Roe.
SIMILAR_IDS = ["t102", "t104", "t201", "t301", "t303", "t401", "t1201", "t1202", "t103"]


@pytest.fixture
def listening(world: DeliveryWorld) -> Iterator[FakeListenBrainz]:
    """ListenBrainz knows Glass Rivers and its similar songs, for the test; radio rests
    nowhere at its start, and keeps no list from before."""
    service = world.services.listenbrainz
    radio = world.services.radio
    assert service is not None and radio is not None
    fake = FakeListenBrainz()
    fake.song("Mara Venn", "Glass Rivers", SIMILAR)
    before = service.http

    async def use(http: httpx.AsyncClient) -> None:
        service.http = http
        service.resting_until = 0.0
        for kept in (service._exact, service._songs, service._artists):
            kept.clear()
        for cache in (service._metadata, service._search, service._similar_songs):
            cache.cache_clear()
        await world.services.store.execute(
            "DELETE FROM discographies WHERE key LIKE ?", ["%:radio:%"]
        )

    world.server.call(lambda: use(httpx.AsyncClient(transport=fake.transport())))
    radio.resting_until = radio.listening_resting_until = radio.lastfm_resting_until = 0.0
    radio.varied = False
    yield fake
    world.server.call(lambda: use(before))
    radio.resting_until = radio.listening_resting_until = radio.lastfm_resting_until = 0.0
    radio.varied = True


def radio_of(
    client: SubsonicClient, world: DeliveryWorld, then: Callable[[], None] = lambda: None
) -> list[str]:
    """Glass Rivers' radio, once its list is made: the song IDs shown. ``then``: done once
    the catalog knows the song, before the radio is asked for."""
    forget(world)
    client.ok("search3", {"query": "glass rivers"})  # (the catalog knows the song)
    then()
    seed = ident("tr", "t101")
    client.ok("getSimilarSongs2", {"id": seed})
    radio = world.services.radio
    assert radio is not None
    deadline = time.monotonic() + 20
    while radio._making and time.monotonic() < deadline:
        time.sleep(0.05)
    found = client.ok("getSimilarSongs2", {"id": seed})["similarSongs2"].get("song", [])
    return [str(s["id"]) for s in found]


def test_a_busy_add_on_s_radio_gets_its_catalog_songs_and_nothing_rests(
    world: DeliveryWorld,
    client: SubsonicClient,
    held: FakeCatalog,
    listening: FakeListenBrainz,
) -> None:
    """The add-on takes two requests at a time and answers the others "busy" (HTTP 503
    ``worker_busy`` with ``Retry-After``, as an add-on whose worker is full does): radio's searches
    are asked again after that time, the list gets every eligible song, and neither radio
    nor searches rest."""
    radio, additions = world.services.radio, world.services.additions
    assert radio is not None and additions is not None
    held.at_once, held.delay["search"] = 2, 0.2
    held.busy_answers = held.most_active = 0
    try:
        with collected("shijhon") as lines:
            songs = radio_of(client, world)
        assert held.busy_answers > 0 and held.most_active <= 2
        # Every eligible song, in order: as the catalog's (Selma Roe's may be the library's own
        # entries, added by an earlier test).
        catalog_only = [ident("tr", own) for own in SIMILAR_IDS if not own.startswith("t12")]
        assert len(songs) == len(SIMILAR_IDS)
        assert [s for s in songs if s in catalog_only] == catalog_only
        assert radio.resting_until < radio.clock() and additions.resting_until < additions.clock()
        assert not any("not ready yet" in line or "unavailable" in line for line in lines)
    finally:
        held.at_once = None
        held.delay.clear()


def test_a_long_not_ready_yet_still_rests_radio(
    world: DeliveryWorld,
    client: SubsonicClient,
    held: FakeCatalog,
    listening: FakeListenBrainz,
) -> None:
    """A "not ready yet" that names a long time (an add-on warming up) fails the list at
    once, and radio rests, as before."""
    radio = world.services.radio
    assert radio is not None
    held.busy_answers = 0

    def warming_up() -> None:
        held.at_once, held.busy_error, held.busy_retry_after = 0, "warming_up", "60"

    try:
        with collected("shijhon.views.radio") as lines:
            songs = radio_of(client, world, warming_up)
        assert not [s for s in songs if s.startswith("sh.")]
        assert any("not ready yet" in line for line in lines)
        assert radio.resting_until > radio.clock()
    finally:
        held.at_once, held.busy_error, held.busy_retry_after = None, "worker_busy", "1"


# --- an add-on that stays busy past a lookup's time --------------------------------------------


@pytest.fixture
def stuck(
    world: DeliveryWorld, held: FakeCatalog, monkeypatch: pytest.MonkeyPatch
) -> Iterator[FakeCatalog]:
    """A catalog request gives up on a busy add-on within a second and a half (its own
    retries: one), and a list tries its busy lookups again for four seconds at most."""
    catalog = world.services.catalog
    radio = world.services.radio
    assert isinstance(catalog, CachedCatalog) and isinstance(catalog.inner, AddonCatalog)
    assert radio is not None
    before = catalog.inner.timeout
    catalog.inner.timeout = 1.5
    monkeypatch.setattr(radio_module, "LATER_SECONDS", 4.0)
    monkeypatch.setattr(radio_module, "LATER_PAUSE", 0.1)

    def calm() -> None:
        radio._busy_total, radio._calm_at, radio._slowed_at = None, 0.0, -math.inf

    calm()
    held.busy_answers = 0
    held.terms.clear()
    held.kinds.clear()
    yield held
    held.busy_terms.clear()
    held.term_status.clear()
    held.term_delay.clear()
    held.status.pop("search", None)
    catalog.inner.timeout = before
    calm()


def aged(world: DeliveryWorld, seconds: float = STALE_REMAKE_SECONDS) -> None:
    """Every radio list saved as if ``seconds`` earlier."""
    world.server.call(
        lambda: world.services.store.execute(
            "UPDATE discographies SET fetched_at = fetched_at - ? WHERE key LIKE ?",
            [seconds, "%:radio:%"],
        )
    )


def made(world: DeliveryWorld) -> None:
    """Until no radio list is being made (20 s at most)."""
    radio = world.services.radio
    assert radio is not None
    deadline = time.monotonic() + 20
    while radio._making and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not radio._making


def test_a_list_whose_lookups_stay_busy_is_saved_without_them_and_made_again(
    world: DeliveryWorld,
    client: SubsonicClient,
    stuck: FakeCatalog,
    listening: FakeListenBrainz,
) -> None:
    """Two of a radio's ten searches are answered busy past their time, again and again:
    the list ends all the same with seven eligible songs (and its artist's radio after them) -
    saved, and shown at once by the next request -, radio's lookups go fewer at once
    meanwhile, and nothing rests. It is made again only once it is half an hour old, by
    the next request then, in the background - now with all nine eligible songs."""
    radio, additions = world.services.radio, world.services.additions
    assert radio is not None and additions is not None
    stuck.busy_terms.update({"low tide": 1000, "harbor lights": 1000})
    left_out = {ident("tr", "t201"), ident("tr", "t103")}
    seed = ident("tr", "t101")
    with collected("shijhon.views.radio") as lines:
        songs = radio_of(client, world)
        assert stuck.busy_answers > 0
        # The seven eligible songs in order (Selma Roe's may be the library's own entries,
        # added by an earlier test), then the artist's radio fills up a list that short.
        others = [ident("tr", own) for own in SIMILAR_IDS if not own.startswith("t12")]
        others = [song for song in others if song not in left_out]
        first = songs[: len(SIMILAR_IDS) - 2]
        assert not left_out & set(first) and [s for s in first if s in others] == others
        assert any("lookups left out (the catalog busy" in line for line in lines)
        assert any("the catalog busy; " in line for line in lines)
        assert radio.resting_until < radio.clock() and additions.resting_until < additions.clock()
        # Saved as incomplete: answered at once, and not made again within half an hour.
        stuck.busy_terms.clear()
        again = client.ok("getSimilarSongs2", {"id": seed})["similarSongs2"].get("song", [])
        assert [str(s["id"]) for s in again] == songs
        assert "; list saved;" in lines[-1] and not radio._making
        aged(world, STALE_REMAKE_SECONDS - 60)
        client.ok("getSimilarSongs2", {"id": seed})
        assert "; list saved;" in lines[-1] and not radio._making
        aged(world, 61)
        before = len(lines)
        client.ok("getSimilarSongs2", {"id": seed})
        # (The remake may log its own line before this one is read.)
        assert any("list saved (refreshing)" in line for line in lines[before:])
        made(world)
    found = client.ok("getSimilarSongs2", {"id": seed})["similarSongs2"].get("song", [])
    ids = [str(s["id"]) for s in found][: len(SIMILAR_IDS)]
    catalog_only = [ident("tr", own) for own in SIMILAR_IDS if not own.startswith("t12")]
    assert [s for s in ids if s in catalog_only] == catalog_only


def test_a_lookup_busy_past_its_time_is_tried_again_once_the_others_are_done(
    world: DeliveryWorld,
    client: SubsonicClient,
    stuck: FakeCatalog,
    listening: FakeListenBrainz,
) -> None:
    """A search answered busy until its time runs out, then no longer: it is tried again
    after the list's other lookups, and the list is whole, in its order, and saved as such
    (the next request finds it fresh)."""
    stuck.busy_terms["low tide"] = 2  # (both tries within the catalog's time)
    with collected("shijhon.views.radio") as lines:
        songs = radio_of(client, world)
        assert stuck.busy_terms["low tide"] == 0
        catalog_only = [ident("tr", own) for own in SIMILAR_IDS if not own.startswith("t12")]
        assert len(songs) == len(SIMILAR_IDS)
        assert [s for s in songs if s in catalog_only] == catalog_only
        assert not any("left out" in line or "failed" in line for line in lines)
        assert any("the catalog busy; " in line for line in lines)  # (and fewer at once)
        client.ok("getSimilarSongs2", {"id": ident("tr", "t101")})
        assert lines[-1].split("; list ")[1].startswith("saved;")


# --- a lookup the add-on fails or does not answer in time ---------------------------------------


@pytest.mark.parametrize("failure", ["no answer in time", "HTTP 502"])
def test_a_lookup_that_fails_while_the_others_are_answered_is_left_out_and_nothing_rests(
    world: DeliveryWorld,
    client: SubsonicClient,
    stuck: FakeCatalog,
    listening: FakeListenBrainz,
    failure: str,
) -> None:
    """One of a radio's ten searches gets no answer within the catalog's time, or the
    add-on's HTTP 502, while the others are answered: that is no outage. It is left out at
    once and not asked again; the list is saved without it as incomplete (shown at once
    by the next request, made again once it is half an hour old), and neither radio nor
    searches rest."""
    radio, additions = world.services.radio, world.services.additions
    assert radio is not None and additions is not None
    if failure == "HTTP 502":
        stuck.term_status["low tide"] = 502
    else:
        stuck.term_delay["low tide"] = 3.0  # (the catalog's time here: 1.5 s)
    seed = ident("tr", "t101")
    with collected("shijhon.views.radio") as lines:
        songs = radio_of(client, world)
        # The eight eligible songs in order (Selma Roe's may be the library's own entries),
        # then the artist's radio fills up a list that short.
        others = [ident("tr", own) for own in SIMILAR_IDS if not own.startswith("t12")]
        others = [song for song in others if song != ident("tr", "t201")]
        first = songs[: len(SIMILAR_IDS) - 1]
        assert ident("tr", "t201") not in first and [s for s in first if s in others] == others
        assert any("lookups left out (the catalog busy, failing" in line for line in lines)
        assert not any("the catalog unavailable" in line for line in lines)
        assert radio.resting_until < radio.clock() and additions.resting_until < additions.clock()
        started = time.monotonic()
        again = client.ok("getSimilarSongs2", {"id": seed})["similarSongs2"].get("song", [])
        assert time.monotonic() - started < 1.0
        assert [str(s["id"]) for s in again] == songs
        assert "; list saved;" in lines[-1] and not radio._making
        aged(world)
        before = len(lines)
        client.ok("getSimilarSongs2", {"id": seed})
        # (The remake may log its own line before this one is read.)
        assert any("list saved (refreshing)" in line for line in lines[before:])
        made(world)
    assert radio.resting_until < radio.clock()


def test_a_rate_limit_ends_a_list_s_lookups_keeps_what_was_found_and_rests_radio(
    world: DeliveryWorld,
    client: SubsonicClient,
    main: FakeAddon,
    stuck: FakeCatalog,
    listening: FakeListenBrainz,
) -> None:
    """The add-on says "too many requests" (HTTP 429, Retry-After) to a radio's third
    search: the list's remaining searches are not asked, what was found is saved as
    incomplete and shown, and radio asks the catalog nothing for a while (a minute at
    least) - nor makes that list again when it is old enough meanwhile."""
    radio = world.services.radio
    assert radio is not None
    stuck.term_status["low tide"] = 429
    main.retry_after = "2"
    try:
        with collected("shijhon.views.radio") as lines:
            songs = radio_of(client, world)
        assert songs[:2] == [ident("tr", "t102"), ident("tr", "t104")]
        assert ident("tr", "t201") not in songs and len(songs) < len(SIMILAR_IDS) - 1
        assert not stuck.searched("harbor lights")  # (the last search: never asked)
        assert any("the catalog rate limited" in line for line in lines)
        assert any("lookups left out" in line for line in lines)
        assert not any("the catalog unavailable" in line for line in lines)
        assert radio.resting_until - radio.clock() > 50
        assert "; list saved;" in lines[-1]
        aged(world)
        with collected("shijhon.views.radio") as lines:
            client.ok("getSimilarSongs2", {"id": ident("tr", "t101")})
        assert "list skipped: resting after a failure (the saved list)" in lines[-1]
        assert not radio._making
    finally:
        main.retry_after = "1"
        time.sleep(2.1)  # (the add-on's own pace asks it again after its Retry-After)


# --- searches for some kinds of items -------------------------------------------------------


def lookups(held: FakeCatalog) -> list[str | None]:
    """The ``kinds`` the radio's song lookups named, in order."""
    titles = [title.lower() for _, title in SIMILAR]
    return [k for t, k in zip(held.terms, held.kinds, strict=True) if any(x in t for x in titles)]


def test_radio_s_lookups_ask_for_songs_alone_and_an_app_s_search_for_everything(
    world: DeliveryWorld,
    client: SubsonicClient,
    stuck: FakeCatalog,
    listening: FakeListenBrainz,
) -> None:
    """Radio's song lookups name ``kinds=track``: the add-on searches its songs alone for
    each (one kind instead of three); an app's search still names none, and gets every
    kind."""
    stuck.kinds.clear()
    before = dict(stuck.filters)
    songs = radio_of(client, world)
    catalog_only = [ident("tr", own) for own in SIMILAR_IDS if not own.startswith("t12")]
    assert [s for s in songs if s in catalog_only] == catalog_only
    found = lookups(stuck)
    assert len(found) >= len(catalog_only) and set(found) == {"track"}
    searched = [k for t, k in zip(stuck.terms, stuck.kinds, strict=True) if t == "glass rivers"]
    assert searched == [None]  # (the app's search)
    grown = {kind: stuck.filters[kind] - before[kind] for kind in before}
    assert grown["track"] == len(found) + 1
    assert grown["album"] == 1  # (the app's search alone)
    others = [k for k in stuck.kinds if k is not None and k != "track"]
    assert grown["artist"] == 1 + len(others) and set(others) <= {"artist"}


def test_an_add_on_that_refuses_kinds_is_searched_without_it_from_then_on(
    world: DeliveryWorld,
    client: SubsonicClient,
    stuck: FakeCatalog,
    listening: FakeListenBrainz,
) -> None:
    """An add-on that answers HTTP 400 to ``kinds``: each search it refused is asked again
    without it at once, the radio gets every song, and later searches no longer name it."""
    _NO_KINDS.clear()
    stuck.kinds.clear()
    stuck.refuses_kinds = True
    try:
        songs = radio_of(client, world)
        catalog_only = [ident("tr", own) for own in SIMILAR_IDS if not own.startswith("t12")]
        assert len(songs) == len(SIMILAR_IDS)
        assert [s for s in songs if s in catalog_only] == catalog_only
        asked = list(zip(stuck.terms, stuck.kinds, strict=True))
        refused = [(i, term) for i, (term, kinds) in enumerate(asked) if kinds is not None]
        # (Those already under way when the first was refused, at most.)
        assert 1 <= len(refused) <= 5
        for i, term in refused:
            assert (term, None) in asked[i + 1 :]
        assert set(lookups(stuck)[-3:]) == {None} and _NO_KINDS
    finally:
        stuck.refuses_kinds = None
        _NO_KINDS.clear()


def test_an_add_on_that_ignores_kinds_answers_as_before(
    world: DeliveryWorld,
    client: SubsonicClient,
    stuck: FakeCatalog,
    listening: FakeListenBrainz,
) -> None:
    """An add-on that ignores ``kinds`` answers every list: the lists not asked for are left
    unread, and the radio is the same."""
    stuck.refuses_kinds = False
    try:
        songs = radio_of(client, world)
        catalog_only = [ident("tr", own) for own in SIMILAR_IDS if not own.startswith("t12")]
        assert len(songs) == len(SIMILAR_IDS)
        assert [s for s in songs if s in catalog_only] == catalog_only
        assert set(lookups(stuck)) == {"track"}
    finally:
        stuck.refuses_kinds = None


def test_a_list_whose_lookups_all_fail_fails_and_rests_radio(
    world: DeliveryWorld,
    client: SubsonicClient,
    stuck: FakeCatalog,
    listening: FakeListenBrainz,
) -> None:
    """Every search answered with the add-on's HTTP 502: nothing shows that the catalog
    answers, so the list fails at its first lookup and radio rests, as before."""
    radio = world.services.radio
    assert radio is not None

    def failing() -> None:
        stuck.status["search"] = 502

    with collected("shijhon.views.radio") as lines:
        songs = radio_of(client, world, failing)
    assert not [s for s in songs if s.startswith("sh.")]
    assert any("the catalog unavailable: add-on error (HTTP 502)" in line for line in lines)
    assert not any("left out" in line for line in lines)
    assert radio.resting_until > radio.clock()


def test_navidrome_s_own_similar_songs_are_waited_for_within_the_budget(
    world: DeliveryWorld,
    client: SubsonicClient,
    listening: FakeListenBrainz,
) -> None:
    """A library song whose radio has nothing to show (radio resting) gets Navidrome's own
    answer - but Navidrome, asking its agents for each similar artist in turn, may take a
    minute: past the request's budget, the answer is an empty list, in time."""
    radio, additions = world.services.radio, world.services.additions
    assert radio is not None and additions is not None
    found = client.ok("search3", {"query": "First Room"})["searchResult3"].get("song", [])
    song = next(str(s["id"]) for s in found if not str(s["id"]).startswith("sh."))
    upstream = additions.upstream
    send = upstream.send

    async def slow(method: str, raw_path: bytes, *args: Any, **kwargs: Any) -> Any:
        if raw_path.endswith(b"getSimilarSongs2"):
            await anyio.sleep(30)
        return await send(method, raw_path, *args, **kwargs)

    budget = additions.budget
    try:
        radio.resting_until = radio.clock() + 60
        additions.budget = 2.0
        quick = client.ok("getSimilarSongs2", {"id": song})  # (Navidrome's, in time)
        assert "similarSongs2" in quick
        radio._own_kept.clear()  # (remembered: the slow one is asked anew)
        upstream.send = slow  # type: ignore[method-assign]
        with collected("shijhon.views.radio") as lines:
            started = time.monotonic()
            answer = client.ok("getSimilarSongs2", {"id": song})
            took = time.monotonic() - started
        assert took < 5
        assert answer["similarSongs2"] == {}
        assert any("Navidrome's own answer not in time: an empty list" in line for line in lines)
        xml = client.request("getSimilarSongs2", {"id": song}, fmt="xml")
        assert xml.status_code == 200 and b"<similarSongs2" in xml.content
    finally:
        upstream.send = send  # type: ignore[method-assign]
        additions.budget = budget
        radio.resting_until = 0.0
        radio._own_kept.clear()

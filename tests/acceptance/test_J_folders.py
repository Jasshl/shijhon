"""Suite J (continued) - the folder methods answer as their ID3 twins do, in their form.

Navidrome 0.65.0 answers ``getIndexes``, ``getMusicDirectory``, ``getAlbumList``,
``getStarred`` and ``search2`` from the same artists and albums as the ID3 methods, with
the same IDs: an artist's directory lists its albums as directory entries, an album's its
songs. So a catalog item keeps its one ID there. ``search2`` gets the additions of
``search3``, a library artist's directory those of its page, and each catalog entry opens
and plays like the one an ID3 answer gives: Navidrome's own entries first and unchanged,
the catalog's after them, in JSON and XML.

What the edition rules read of a library album and its directory entry does not say (its
release type) is read from Navidrome's ID3 answer: an owned single does not hide the
catalog's album of the same name in a folder view either.

An artist's directory lists the caller's selected library: a release in the library whose
album the selection hides keeps its catalog entry there, and opens the library's album.

Albums shown complete in directories and folder lists: ``test_I_first_use.py`` and
``test_I_pending.py``; the newest folder list: ``test_G_new_releases.py``.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from shijhon.catalog.model import CatalogRelease
from shijhon.matching.grouping import PREVIOUS_RULE
from tests.acceptance.test_J_contract import check, item
from tests.acceptance.test_J_xml import both, entries, own_elements_as_navidrome_wrote_them
from tests.conftest import NavidromeFactory
from tests.harness.collection import prepare_collection, select_catalog
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.fake_addon import FakeTrack
from tests.harness.library import Album, Track, write_album
from tests.harness.replay import Replay, fixture
from tests.harness.subsonic import SubsonicClient

HOST = {"host": "music.test"}  # Navidrome builds image URLs from the request's host
ARTIST = "Oren Garrow"
TERM = ARTIST.lower()
CATALOG_ALBUM = "900000296"  # the catalog's album "Iron Wolves" (13 tracks)
OWNED = [
    Album(
        ARTIST,
        "Hollow 2",
        (Track("One", 1), Track("Two", 2)),
        recording_date="1995",
        cover_file=True,
    ),
    Album(ARTIST, "Open Lanterns", (Track("Open Lanterns", 1, isrc="ZZSHJ0000228"),)),
    # A single named like an album of the catalog: tagged a single, it is not that album.
    Album(ARTIST, "Iron Wolves", (Track("Iron Wolves", 1),), release_type="single"),
]
FOLDER_ARTIST = {"id", "name", "coverArt", "artistImageUrl"}


@pytest.fixture(scope="module")
def replay() -> Replay:
    replay = Replay()
    replay.aliases[TERM] = str(fixture("search-single-vs-album")["params"]["term"])
    return replay


@pytest.fixture(scope="module")
def world(
    navidrome_factory: NavidromeFactory,
    tmp_path_factory: pytest.TempPathFactory,
    replay: Replay,
) -> Iterator[DeliveryWorld]:
    # 0.64's album rule, which libraries scanned before 0.65 keep: the owned single "Iron
    # Wolves" (no release date) stays apart from the catalog's album of that name (under
    # 0.65's default they would be one album).
    nd = navidrome_factory({"ND_PID_ALBUM": PREVIOUS_RULE})
    for album in OWNED:
        write_album(nd.music, album)
    nd.scan(full=True)
    nd.wait_artwork()  # (cover IDs settle: answers are compared with Navidrome's)
    with delivery_world(nd, tmp_path_factory.mktemp("folders"), catalog=replay.catalog()) as w:
        prepare_collection(nd, w.server)
        yield w


@pytest.fixture
def client(world: DeliveryWorld) -> Iterator[SubsonicClient]:
    c = world.client(headers=HOST, client="FolderClient")
    yield c
    c.close()


def navidrome(world: DeliveryWorld) -> SubsonicClient:
    return world.nd.client(headers=HOST, client="FolderClient")


def added(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [e for e in entries if str(e["id"]).startswith("sh.")]


def ids(entries: list[dict[str, Any]]) -> list[str]:
    return [str(e["id"]) for e in entries]


def artist_id(world: DeliveryWorld) -> str:
    found = navidrome(world).ok("search3", {"query": TERM, "albumCount": 0, "songCount": 0})
    return str(found["searchResult3"]["artist"][0]["id"])


# --- search2 ----------------------------------------------------------------------------------


def test_search2_is_navidrome_s_answer_with_what_search3_adds(
    world: DeliveryWorld, client: SubsonicClient
) -> None:
    own = navidrome(world).ok("search2", {"query": TERM})["searchResult2"]
    found = client.ok("search2", {"query": TERM})["searchResult2"]
    id3 = client.ok("search3", {"query": TERM})["searchResult3"]
    for kind in ("artist", "album", "song"):
        theirs = own.get(kind, [])
        assert theirs and found[kind][: len(theirs)] == theirs, kind  # first, and unchanged
        assert all(str(e["id"]).startswith("sh.") for e in found[kind][len(theirs) :]), kind
        # The same catalog items, in the same order, under the same IDs.
        assert ids(added(found.get(kind, []))) == ids(added(id3.get(kind, []))), kind
    assert added(found["album"]) and added(found["song"])
    # The owned single is no album: the catalog's album of its name is still found.
    assert f"sh.al.demo.{CATALOG_ALBUM}" in ids(found["album"])


def test_search2_entries_are_shaped_like_navidrome_s(client: SubsonicClient) -> None:
    found = client.ok("search2", {"query": TERM})["searchResult2"]
    assert check("song", found["album"])[1]  # albums are directory entries
    assert check("song", found["song"])[1]
    for album in added(found["album"]):
        assert album["isDir"] is True and album["mediaType"] == "album"
        assert album["parent"] == album["artistId"] and album["title"] == album["name"]
    for song in added(found["song"]):
        assert song["isDir"] is False and song["parent"] == song["albumId"]


def test_search2_lists_catalog_artists_as_folder_artists(
    world: DeliveryWorld, client: SubsonicClient, replay: Replay
) -> None:
    replay.aliases["wren loring"] = str(fixture("search-covers")["params"]["term"])
    found, _ = both(client, "search2", {"query": "wren loring"})
    artists = added(found["searchResult2"]["artist"])
    id3 = client.ok("search3", {"query": "wren loring"})["searchResult3"]
    assert artists and ids(artists) == ids(added(id3["artist"]))
    for artist in artists:
        assert {"id", "name"} <= set(artist) <= FOLDER_ARTIST
        assert artist["coverArt"] == f"ar-{artist['id']}"
    # A catalog artist opens as a directory of its albums.
    band = f"sh.ar.demo.{item('artist-band')}"
    directory = client.ok("getMusicDirectory", {"id": band})["directory"]
    assert directory["id"] == band and all(c["parent"] == band for c in directory["child"])


def test_search2_in_xml_keeps_navidrome_s_elements(
    world: DeliveryWorld, client: SubsonicClient
) -> None:
    params = {"query": TERM}
    _, ours = both(client, "search2", params)
    theirs = navidrome(world).request("search2", params, fmt="xml")
    for kind in ("artist", "album", "song"):
        own, catalog = own_elements_as_navidrome_wrote_them(ours, theirs, f"searchResult2/{kind}")
        assert own and (catalog or kind == "artist")


def test_search2_adds_nothing_where_search3_adds_nothing(
    world: DeliveryWorld, client: SubsonicClient
) -> None:
    direct = navidrome(world)
    for params in ({"query": ""}, {"query": "or"}, {"query": TERM, "albumCount": 600}):
        assert client.ok("search2", params) == direct.ok("search2", params), params
    jsonp = client.request("search2", {"query": TERM, "f": "jsonp", "callback": "cb"}, fmt="xml")
    assert jsonp.text.startswith("cb(") and "sh.al." not in jsonp.text
    head = client.request("search2", {"query": TERM}, http_method="HEAD")
    assert head.status_code == 200 and head.content == b""


# --- an artist's directory ----------------------------------------------------------------------


def test_an_artist_s_directory_lists_what_the_artist_s_page_lists(
    world: DeliveryWorld, client: SubsonicClient
) -> None:
    artist = artist_id(world)
    own = navidrome(world).ok("getMusicDirectory", {"id": artist})["directory"]
    directory = client.ok("getMusicDirectory", {"id": artist})["directory"]
    page = client.ok("getArtist", {"id": artist})["artist"]
    children = directory["child"]
    assert children[: len(own["child"])] == own["child"]  # Navidrome's, first and unchanged
    assert {k: v for k, v in directory.items() if k != "child"} == {
        k: v for k, v in own.items() if k != "child"
    }
    extra = children[len(own["child"]) :]
    assert extra and ids(extra) == ids(added(page["album"]))
    assert f"sh.al.demo.{CATALOG_ALBUM}" in ids(extra)  # (the owned single is no album)
    assert check("song", children) == (len(own["child"]), len(extra))
    for album, card in zip(extra, added(page["album"]), strict=True):
        assert album["isDir"] is True and album["parent"] == artist
        assert (album["title"], album["songCount"], album["duration"]) == (
            card["name"],
            card["songCount"],
            card["duration"],
        )
    # The catalog's ID of an artist the library has: the library artist's directory.
    catalog = f"sh.ar.demo.{item('artist-duo')}"
    assert client.ok("getMusicDirectory", {"id": catalog})["directory"] == directory


def test_album_facts_are_read_once_and_kept(world: DeliveryWorld, client: SubsonicClient) -> None:
    """What the edition rules read of the library's albums is asked of Navidrome once -
    the artist's page as Shijhon's service account reads it, the same for every account -
    not with every folder or search that shows them."""
    additions = world.services.additions
    asked: list[str] = []
    page, facts = additions._service_page, additions._album_facts

    async def counted_page(artist: str) -> Any:
        asked.append("service getArtist")
        return await page(artist)

    async def counted_facts(call: Any, method: str, values: Any) -> Any:
        asked.append(method)
        return await facts(call, method, values)

    additions._facts.clear()
    additions._service_page = counted_page  # type: ignore[method-assign]
    additions._album_facts = counted_facts  # type: ignore[method-assign]
    try:
        artist = artist_id(world)
        first = client.ok("getMusicDirectory", {"id": artist})["directory"]
        for _ in range(2):
            assert client.ok("getMusicDirectory", {"id": artist})["directory"] == first
            found = client.ok("search2", {"query": TERM})["searchResult2"]
            assert f"sh.al.demo.{CATALOG_ALBUM}" in ids(found["album"])
    finally:
        additions.__dict__.pop("_service_page", None)
        additions.__dict__.pop("_album_facts", None)
    assert asked == ["service getArtist"]  # (the search's albums are the artist's: kept)


def test_an_artist_s_directory_in_xml(world: DeliveryWorld, client: SubsonicClient) -> None:
    params = {"id": artist_id(world)}
    _, ours = both(client, "getMusicDirectory", params)
    theirs = navidrome(world).request("getMusicDirectory", params, fmt="xml")
    own, catalog = own_elements_as_navidrome_wrote_them(ours, theirs, "directory/child")
    assert own == len(OWNED) and catalog


def test_other_directories_and_formats_are_navidrome_s(
    world: DeliveryWorld, client: SubsonicClient
) -> None:
    direct = navidrome(world)
    artist = artist_id(world)
    album = direct.ok("getMusicDirectory", {"id": artist})["directory"]["child"][0]["id"]
    for fmt in ("json", "xml"):
        for ident in (album, "no-such-directory"):
            ours = client.request("getMusicDirectory", {"id": ident}, fmt=fmt)  # type: ignore[arg-type]
            theirs = direct.request("getMusicDirectory", {"id": ident}, fmt=fmt)  # type: ignore[arg-type]
            assert ours.content == theirs.content, (fmt, ident)
    jsonp = client.request(
        "getMusicDirectory", {"id": artist, "f": "jsonp", "callback": "cb"}, fmt="xml"
    )
    assert jsonp.text.startswith("cb(") and "sh.al." not in jsonp.text
    head = client.request("getMusicDirectory", {"id": artist}, http_method="HEAD")
    assert head.status_code == 200 and head.content == b""
    indexes = client.ok("getIndexes")["indexes"]
    assert indexes["index"] == direct.ok("getIndexes")["indexes"]["index"]  # no catalog artists


def test_a_catalog_album_of_a_directory_opens_and_plays(
    world: DeliveryWorld, client: SubsonicClient
) -> None:
    children = client.ok("getMusicDirectory", {"id": artist_id(world)})["directory"]["child"]
    card = next(c for c in children if c["id"] == f"sh.al.demo.{CATALOG_ALBUM}")
    opened, _ = both(client, "getMusicDirectory", {"id": card["id"]})
    directory = opened["directory"]
    songs = directory["child"]
    assert directory["id"] == card["id"] and directory["songCount"] == len(songs) == 13
    assert all(s["parent"] == card["id"] and not s["isDir"] for s in songs)
    assert songs == client.ok("getAlbum", {"id": card["id"]})["album"]["song"]
    song = next(s for s in songs if s["isrc"])
    addon = world.addon("Folder source")
    world.add_source(addon)
    addon.add(FakeTrack(isrc=song["isrc"][0], audio=world.audio("folder-song")))
    played = client.request("stream", {"id": song["id"]})
    assert played.status_code == 200 and played.content[:4] == b"fLaC"


# --- the selected library -----------------------------------------------------------------------


def test_a_release_the_selection_hides_keeps_its_entry_in_the_directory(
    world: DeliveryWorld, client: SubsonicClient
) -> None:
    """In the library, but not in this account's selection: the catalog album's directory
    entry stays the catalog's, once, and opens the library's album - as in a selected
    search."""
    artist = artist_id(world)
    card = f"sh.al.demo.{CATALOG_ALBUM}"
    catalog = world.services.catalog
    assert catalog is not None

    async def release() -> CatalogRelease:
        return await catalog.album(CATALOG_ALBUM)

    async def native() -> str | None:
        row = await world.services.store.fetchone(
            "SELECT album_id FROM releases WHERE ref = ?", [f"demo:{CATALOG_ALBUM}"]
        )
        return str(row["album_id"]) if row else None

    found = world.server.call(release)
    if world.server.call(native) is None:  # (the play above added it already, or not)
        world.materialize(found)
    album = world.server.call(native)
    assert album is not None
    # Taken out of this account's library explicitly, whatever brought it in.
    select_catalog(world.nd, world.server, [f"demo:{t.ref.id}" for t in found.tracks], saved=False)
    for fmt in ("json", "xml"):
        if fmt == "json":
            listed = ids(client.ok("getMusicDirectory", {"id": artist})["directory"]["child"])
        else:
            _, answer = both(client, "getMusicDirectory", {"id": artist})
            listed = [e.get("id") or "" for e in entries(answer, "directory/child")]
        assert listed.count(card) == 1 and album not in listed, fmt
    # The artist's page shows every album of the library (it is not selected).
    page = ids(client.ok("getArtist", {"id": artist})["artist"]["album"])
    assert album in page and card not in page
    opened = client.ok("getMusicDirectory", {"id": card})["directory"]
    assert opened["id"] == album and opened["songCount"] == len(opened["child"]) == 13

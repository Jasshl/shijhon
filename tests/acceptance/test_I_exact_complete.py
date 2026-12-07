"""Suite I (continued) - an owned album a match found to have every song of a catalog
release is that release, whatever the release's title adds.

The library has the single "Harbor Lights"; the catalog has it as "Harbor Lights (feat.
Ostin Vale) - Single", and the album's saved match is ``complete`` with that release. Search
results and artist pages show the owned single only, in JSON and XML; the catalog album's
ID opens the owned album, and a star of it or a playlist entry of its song uses the owned
album and song, adding nothing. Other releases keep their cards: a remix single, an album
with the same song, a clean/explicit pair (one card), another artist's single of the title,
and the editions of an owned album not matched yet. An owned album shown complete before
its fill hides its release's card, as before.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Iterator
from typing import Any, Literal

import pytest

from shijhon.catalog.model import (
    CatalogRef,
    CatalogRelease,
    CatalogTrack,
    ReleaseKind,
    release_data,
)
from shijhon.fill.fills import Decision
from shijhon.matching.matcher import confirm
from tests.conftest import NavidromeFactory
from tests.harness import xsd
from tests.harness.collection import prepare_collection
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.library import Album, Track, write_album
from tests.harness.replay import Replay

NS = "{http://subsonic.org/restapi}"
ARTIST, GUEST, OTHER_ARTIST = "Mira Calloway", "Ostin Vale", "Jun Okara"
ARTIST_ID = "900009800"
Format = Literal["json", "xml"]
FORMATS: tuple[Format, ...] = ("json", "xml")

SINGLE = Album(ARTIST, "Harbor Lights", (Track("Harbor Lights", 1, seconds=3),),
               recording_date="2021")  # fmt: skip
ENGINES = Album(ARTIST, "Quiet Engines", (Track("Quiet Engines", 1, seconds=4),),
                recording_date="2019")  # fmt: skip
LANTERN = Album(
    ARTIST,
    "Lantern Bay",
    (Track("First Light", 1, seconds=3), Track("Low Tide", 2, seconds=4)),
    recording_date="2018",
)


def release(
    ident: str,
    title: str,
    kind: ReleaseKind,
    date: str,
    songs: list[tuple[str, int]],
    *,
    artist: str = ARTIST,
    explicit: bool = False,
    clean: bool = False,
) -> CatalogRelease:
    ref = CatalogRef("demo", ident)
    tracks = tuple(
        CatalogTrack(
            CatalogRef("demo", f"{ident}{n:02d}"),
            song,
            artist,
            seconds * 1000,
            number=n,
            album=ref,
            album_title=title,
            release_date=date,
            explicit=explicit,
            clean=clean,
        )
        for n, (song, seconds) in enumerate(songs, 1)
    )
    return CatalogRelease(
        ref,
        title,
        artist,
        kind,
        date,
        tracks,
        explicit=explicit,
        clean=clean,
        track_count=len(tracks),
        artist_refs=(CatalogRef("demo", ARTIST_ID),) if artist == ARTIST else (),
    )


SINGLE_KIND, ALBUM_KIND = ReleaseKind.SINGLE, ReleaseKind.ALBUM
FEAT = release("900009801", f"Harbor Lights (feat. {GUEST}) - Single", SINGLE_KIND,
               "2021-04-02", [(f"Harbor Lights (feat. {GUEST})", 3)])  # fmt: skip
REMIX = release("900009802", "Harbor Lights (Night Remix) - Single", SINGLE_KIND,
                "2021-06-01", [("Harbor Lights (Night Remix)", 5)])  # fmt: skip
TIDEWATER = release("900009803", "Tidewater", ALBUM_KIND, "2022-01-01",
                    [("Harbor Lights", 3), ("Salt Road", 4), ("Breakwater", 5)])  # fmt: skip
BOATS = release("900009804", "Paper Boats - Single", SINGLE_KIND, "2020-03-01",
                [("Paper Boats", 4)], explicit=True)  # fmt: skip
BOATS_CLEAN = release("900009805", "Paper Boats - Single", SINGLE_KIND, "2020-03-01",
                      [("Paper Boats", 4)], clean=True)  # fmt: skip
ENGINES_FEAT = release("900009806", f"Quiet Engines (feat. {GUEST}) - Single", SINGLE_KIND,
                       "2019-05-01", [(f"Quiet Engines (feat. {GUEST})", 4)])  # fmt: skip
LANTERN_BAY = release("900009807", "Lantern Bay", ALBUM_KIND, "2018-02-01",
                      [("First Light", 3), ("Low Tide", 4), ("Harbor Wall", 5),
                       ("Night Ferry", 3)])  # fmt: skip
OTHER = release("900009808", "Harbor Lights - Single", SINGLE_KIND, "2015-01-01",
                [("Harbor Lights", 6)], artist=OTHER_ARTIST)  # fmt: skip
MINE = (FEAT, REMIX, TIDEWATER, BOATS, BOATS_CLEAN, ENGINES_FEAT, LANTERN_BAY)


def card(r: CatalogRelease) -> str:
    return f"sh.al.demo.{r.ref.id}"


def song_id(r: CatalogRelease, n: int = 1) -> str:
    return f"sh.tr.demo.{r.ref.id}{n:02d}"


def replay_for_complete() -> Replay:
    replay = Replay()
    for r in (*MINE, OTHER):
        path = f"albums/{r.ref.id}"
        replay.by_path[path] = {"name": path, "path": path, "status": 200, "body": release_data(r)}
    path = f"artists/{ARTIST_ID}"
    artist = {"ref": {"catalog": "demo", "id": ARTIST_ID}, "name": ARTIST}
    replay.by_path[path] = {"name": path, "path": path, "status": 200, "body": artist}
    path = f"artists/{ARTIST_ID}/releases"
    listed = [{k: v for k, v in release_data(r).items() if k != "tracks"} for r in MINE]
    replay.by_path[path] = {"name": path, "path": path, "status": 200, "body": listed}

    def search(term: str, albums: list[CatalogRelease], artists: list[Any]) -> None:
        replay.searches[term] = {
            "name": f"search-{term}",
            "path": "search",
            "status": 200,
            "params": {"term": term},
            "body": {
                "artists": artists,
                "albums": [
                    {k: v for k, v in release_data(r).items() if k != "tracks"} for r in albums
                ],
                "songs": [release_data(r)["tracks"][0] for r in albums],
            },
        }

    search(ARTIST.lower(), list(MINE), [artist])
    search("harbor lights", [FEAT, REMIX, TIDEWATER, OTHER], [])
    return replay


@pytest.fixture(scope="module")
def world(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[DeliveryWorld]:
    nd = navidrome_factory()
    for album in (SINGLE, ENGINES, LANTERN):
        write_album(nd.music, album)
    nd.scan(full=True)
    fill = {"enabled": True, "pass_start_seconds": 3600}
    replay = replay_for_complete()
    with delivery_world(
        nd, tmp_path_factory.mktemp("exact-complete"), catalog=replay.catalog(), fill=fill
    ) as w:
        fills = w.services.fills
        assert fills is not None

        async def prepare() -> None:
            assert fills is not None
            fills.spawn = None  # (no view or search matches an album here)
            single = await fills._owned(album_id(w, SINGLE.title))
            assert single is not None
            links = confirm(single, FEAT)
            assert links is not None and len(links) == 1
            ref = str(FEAT.ref)
            matched = Decision("complete", "every track is owned", FEAT, links, [ref], ref)
            await fills._record(single.id, matched, single)
            lantern = await fills._owned(album_id(w, LANTERN.title))
            assert lantern is not None
            links = confirm(lantern, LANTERN_BAY)
            assert links is not None
            ref = str(LANTERN_BAY.ref)
            shown = Decision("deferred", "", LANTERN_BAY, links, [ref], ref)
            await fills._record(lantern.id, shown, lantern)

        w.server.call(prepare)
        prepare_collection(nd, w.server)
        yield w


def album_id(world: DeliveryWorld, title: str) -> str:
    found = world.nd.client().ok("search3", {"query": title, "artistCount": 0, "songCount": 0})
    [ident] = [a["id"] for a in found["searchResult3"]["album"] if a["name"] == title]
    return str(ident)


def owned_song(world: DeliveryWorld, album: str) -> str:
    [song] = world.nd.client().ok("getAlbum", {"id": album})["album"]["song"]
    return str(song["id"])


def answer(world: DeliveryWorld, method: str, params: dict[str, str], fmt: Format) -> Any:
    """The answer's element (``searchResult3``, ``artist``) as JSON, or its XML element."""
    key = {"search3": "searchResult3", "getArtist": "artist"}[method]
    client = world.client(client="exact-complete")
    try:
        if fmt == "json":
            return client.ok(method, params)[key]
        response = client.request(method, params, fmt="xml")
        assert response.status_code == 200 and xsd.valid(response.content)
        found = ET.fromstring(response.content).find(NS + key)  # noqa: S314 - test data
        assert found is not None
        return found
    finally:
        client.close()


def ids(found: Any, kind: str) -> list[str]:
    if isinstance(found, ET.Element):
        return [str(e.attrib["id"]) for e in found.findall(NS + kind)]
    return [str(e["id"]) for e in found.get(kind, [])]


def artist_id(world: DeliveryWorld) -> str:
    found = world.nd.client().ok("search3", {"query": ARTIST, "albumCount": 0, "songCount": 0})
    [ident] = [a["id"] for a in found["searchResult3"]["artist"] if a["name"] == ARTIST]
    return str(ident)


def library_writes(world: DeliveryWorld) -> tuple[int, int, int]:
    async def read() -> tuple[int, int, int]:
        store = world.services.store
        counts = []
        for table in ("releases", "placeholders", "track_links"):
            row = await store.fetchone(f"SELECT COUNT(*) AS n FROM {table}")  # noqa: S608
            counts.append(int(row["n"]) if row else 0)
        return counts[0], counts[1], counts[2]

    return world.server.call(read)


@pytest.mark.parametrize("fmt", FORMATS)
def test_the_artist_page_shows_the_owned_single_once_and_other_releases_beside_it(
    world: DeliveryWorld, fmt: Format
) -> None:
    page = ids(answer(world, "getArtist", {"id": artist_id(world)}, fmt), "album")
    single = album_id(world, SINGLE.title)
    assert single in page
    assert card(FEAT) not in page  # the owned single's own release
    assert card(LANTERN_BAY) not in page  # shown complete before its fill, as before
    for kept in (REMIX, TIDEWATER, ENGINES_FEAT):  # a remix, an album, an unmatched album
        assert card(kept) in page, kept.title
    assert len({card(BOATS), card(BOATS_CLEAN)} & set(page)) == 1  # one card for the pair


@pytest.mark.parametrize("fmt", FORMATS)
def test_a_search_shows_the_owned_single_once(world: DeliveryWorld, fmt: Format) -> None:
    found = answer(world, "search3", {"query": "harbor lights"}, fmt)
    albums = ids(found, "album")
    assert album_id(world, SINGLE.title) in albums
    assert card(FEAT) not in albums
    for kept in (REMIX, TIDEWATER, OTHER):
        assert card(kept) in albums, kept.title
    songs = ids(found, "song")
    assert song_id(FEAT) not in songs  # the owned song is the release's song
    assert song_id(REMIX) in songs and song_id(OTHER) in songs


def test_the_catalog_album_s_id_opens_the_owned_album(world: DeliveryWorld) -> None:
    single = album_id(world, SINGLE.title)
    client = world.client(client="exact-open")
    try:
        assert client.ok("getAlbum", {"id": card(FEAT)})["album"]["id"] == single
        directory = client.ok("getMusicDirectory", {"id": card(FEAT)})["directory"]
        assert directory["id"] == single
    finally:
        client.close()
    assert library_writes(world) == (0, 0, 0)


def test_a_star_or_playlist_entry_of_the_release_uses_the_owned_album_and_song(
    world: DeliveryWorld,
) -> None:
    """Before, the release's use was refused ("could not add the album's missing songs")
    and a playlist left its song out."""
    single = album_id(world, SINGLE.title)
    song = owned_song(world, single)
    commits, fills = world.services.commits, world.services.fills
    assert commits is not None and fills is not None
    albums_before = world.nd.client().ok("getArtist", {"id": artist_id(world)})["artist"]
    client = world.client(client="exact-use")
    try:
        client.ok("star", {"albumId": card(FEAT)})
        starred = client.ok("getStarred2")["starred2"]
        assert [a["id"] for a in starred.get("album", [])] == [single]
        made = client.ok("createPlaylist", {"name": "Harbor", "songId": song_id(FEAT)})
        assert [e["id"] for e in made["playlist"]["entry"]] == [song]
        client.ok("star", {"id": song_id(FEAT)})
        starred = client.ok("getStarred2")["starred2"]
        assert [s["id"] for s in starred.get("song", [])] == [song]
    finally:
        client.close()
    assert library_writes(world) == (0, 0, 0)
    assert commits.materializations == 0 and fills.fills == 0
    albums_after = world.nd.client().ok("getArtist", {"id": artist_id(world)})["artist"]
    assert albums_after["albumCount"] == albums_before["albumCount"]

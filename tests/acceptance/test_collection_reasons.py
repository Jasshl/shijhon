"""Each account's Your library, as apps see it: what the account keeps, for each account.

Your library holds every whole album - its songs as the library has them, placeholders
with or without audio included - with one of the account's own imports (shared originals
count for everyone until import ownership is reviewed), an album it favorited or added,
and every song it favorited, plus what it added by hand on the Collection page, less what
it removed there. Plays, ratings, playlists (also imported and generated ones), bookmarks,
shares, downloads and audio prepared on the Downloads page bring nothing in; another
account's choices never count for an account. Album lists show the albums kept as albums
unless the account chose every album with a song it keeps.

The library is shaped like the owner's: an owned album completed with placeholders (one
delivered), an owned album, a catalog album a playlist import used, one a discovery mix
used, catalog albums to favorite - through Shijhon and at Navidrome itself -, a second
account, an account that gets real audio only, an account that chose everything by hand
(its library is the whole library), and one account for each app action with an album of
its own.
"""

from __future__ import annotations

import html
import json
import re
import secrets
import threading
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from typing import Any, Literal
from urllib.parse import urlencode

import httpx
import pytest
from aiolimiter import AsyncLimiter

from shijhon.catalog.base import SearchResults
from shijhon.catalog.model import CatalogRef, CatalogRelease, release_from_data
from shijhon.collection.contracts import Query
from tests.acceptance.test_R_playlist_imports import submit
from tests.acceptance.test_R_playlists import create_mix, wait_state
from tests.conftest import NavidromeFactory
from tests.harness import xsd
from tests.harness.collection import prepare_collection, select_catalog
from tests.harness.collection_app import prepared_searches
from tests.harness.dashboard import LASTFM_SOURCES, Browser
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.engine import catalog_release
from tests.harness.fake_addon import FakeTrack
from tests.harness.library import Album, Track, simple_album, write_album
from tests.harness.navidrome import ADMIN_PASSWORD, ADMIN_USER
from tests.harness.replay import Replay, fixture
from tests.harness.subsonic import SubsonicClient

NS = "{http://subsonic.org/restapi}"
PASSWORD = "invented-reasons-password"
SECOND, ANALYZER, WHOLE = "second", "analyzer", "whole"
# One account per app action, each with a catalog album of its own.
PLAYER, RATER, LISTER, ADDER, MARKER, DOWNLOADER, FAN, PREPARER = (
    "player",
    "rater",
    "lister",
    "adder",
    "marker",
    "downloader",
    "fan",
    "preparer",
)
# More accounts.
BIG, NATIVE_BIG, REPORTER, SHARER = "big", "nativebig", "reporter", "sharer"
ACTION_ACCOUNTS = (
    PLAYER,
    RATER,
    LISTER,
    ADDER,
    MARKER,
    DOWNLOADER,
    FAN,
    PREPARER,
    BIG,
    NATIVE_BIG,
    REPORTER,
    SHARER,
)
OWNED = Album(
    "Jonah Fairbanks",
    "wild stones",
    (Track("FROZEN", 1, isrc="ZZSHJ0000087"), Track("violet", 2, isrc="ZZSHJ0000088")),
    recording_date="2010",
)
OWNED_ONLY = simple_album("Owned Band", "Owned Record", 2)
FILLED = release_from_data(fixture("album-ep-without-suffix")["body"])  # wild stones, 9
IMPORTED = release_from_data(fixture("album-feat-standard")["body"])  # Iron Wolves
GENERATED = release_from_data(fixture("album-twins-explicit")["body"])  # CRIMSON.
FAVORITE = release_from_data(fixture("album-anniversary-standard")["body"])  # Salt 2
AT_NAVIDROME = catalog_release("reasons-native", "Quiet Harbor", "Invented Lantern", 3)
SECOND_CHOICE = catalog_release("reasons-second", "Second Choice", "Invented Second", 2)
# Added by hand and undone (a Save stays in the account's history).
HAND_PICK = catalog_release("reasons-hand", "Hand Pick", "Invented Hand", 2)
COMPILATION = release_from_data(fixture("album-soundtrack-compilation")["body"])


def action_release(key: str, title: str, artist: str) -> CatalogRelease:
    """A two-song catalog album whose recordings can be attributed (catalog item IDs have
    no hyphens)."""
    made = catalog_release(key, title, artist, 2)
    tracks = tuple(replace(t, ref=CatalogRef("test", f"{key}{t.number}")) for t in made.tracks)
    return replace(made, tracks=tracks)


PLAYED = action_release("libplayed", "Played Record", "Invented Player")
BROWSED = action_release("libbrowsed", "Browsed Record", "Invented Browser")
RATED = action_release("librated", "Rated Record", "Invented Rater")
LISTED = action_release("liblisted", "Listed Record", "Invented Lister")
ADDED = action_release("libadded", "Added Record", "Invented Adder")
MARKED = action_release("libmarked", "Marked Record", "Invented Marker")
DOWNLOADED = action_release("libdownloaded", "Downloaded Record", "Invented Downloader")
FAVED = action_release("libfaved", "Faved Record", "Invented Fan")
PREPARED = action_release("libprepared", "Prepared Record", "Invented Preparer")
BIG_LISTED = action_release("libbiglisted", "Long Playlist Record", "Invented Big")
NATIVE_LISTED = action_release("libnativelisted", "Website Playlist Record", "Invented Site")
REPORTED = action_release("libreported", "Reported Record", "Invented Reporter")
SHARED = action_release("libshared", "Shared Record", "Invented Sharer")
ACTION_RELEASES = (
    PLAYED,
    BROWSED,
    RATED,
    LISTED,
    ADDED,
    MARKED,
    DOWNLOADED,
    FAVED,
    PREPARED,
    BIG_LISTED,
    NATIVE_LISTED,
    REPORTED,
    SHARED,
)
MIXED = GENERATED.tracks[:3]  # the discovery mix's songs
Format = Literal["json", "xml"]


@dataclass
class Library:
    world: DeliveryWorld
    owner: str
    albums: dict[str, str]  # title -> album ID
    songs: dict[str, list[str]]  # title -> its songs, as Navidrome has them
    native: dict[str, str]  # catalog song ref -> its library song
    delivered: str
    owned: list[str]  # the original files' songs
    second: str = ""
    ids: dict[str, str] = field(default_factory=dict)  # account name -> its ID
    clients: list[SubsonicClient] = field(default_factory=list)

    def client(self, user: str = ADMIN_USER, password: str = ADMIN_PASSWORD) -> SubsonicClient:
        c = SubsonicClient(self.world.server.base_url, user, password)
        self.clients.append(c)
        return c

    def all_songs(self, *titles: str) -> set[str]:
        return {s for t in titles for s in self.songs[t]}

    def whole(self, *titles: str) -> dict[str, int]:
        """These albums, whole: album ID -> its song count (``listed``)."""
        return {self.albums[t]: len(self.songs[t]) for t in titles}

    def album_list(self, user: str, value: str) -> None:
        """What ``user``'s album lists show: ``whole`` or ``any``."""

        async def choose() -> None:
            collection = self.world.services.collection
            assert collection is not None
            await collection.profiles.set_album_list(self.ids[user], value)

        self.world.server.call(choose)

    def collected(self, user: str, release: CatalogRelease) -> bool:
        """Whether ``user``'s activity on a song of ``release`` was recorded."""
        songs = [self.native[str(t.ref)] for t in release.tracks]

        async def read() -> bool:
            row = await self.world.services.store.fetchone(
                "SELECT 1 FROM collection_history h JOIN collection_tracks t"
                " ON t.library_id=h.library_id AND t.track_key=h.track_key"
                " WHERE h.owner_id=? AND t.song_id IN (SELECT value FROM json_each(?))",
                [self.ids[user], json.dumps(songs)],
            )
            return row is not None

        return bool(self.world.server.call(read))

    def use(self, user: str, profile: str) -> None:
        """The library ``user``'s apps use (``Use in my apps``; an account that never signed
        in to the dashboard has no sign-in to check it with, so set directly)."""

        async def activate() -> None:
            collection = self.world.services.collection
            assert collection is not None
            await collection.profiles.activate(self.ids[user], profile)

        self.world.server.call(activate)


def ok(client: SubsonicClient, method: str, params: Any = (), **kwargs: Any) -> dict[str, Any]:
    """The answer to one request, as an app sends it (apps do not ask again after an
    answer that the view is being prepared)."""
    response = client.request(method, params, **kwargs)
    body: dict[str, Any] = response.json()["subsonic-response"]
    assert body.get("status") == "ok", body
    return body


def entries(client: SubsonicClient, method: str, params: dict[str, Any], fmt: Format) -> Any:
    """The answer's song and album entries by kind (XML: each element's attributes)."""
    container = {
        "getAlbumList2": "albumList2",
        "getAlbumList": "albumList",
        "getRandomSongs": "randomSongs",
    }.get(method.removesuffix(".view"), "searchResult3")
    if fmt == "json":
        found = ok(client, method, params)[container]
        return {kind: list(found.get(kind) or []) for kind in ("album", "song", "artist")}
    answer = client.request(method, params, fmt="xml")
    assert answer.status_code == 200 and xsd.valid(answer.content), answer.text
    root = ET.fromstring(answer.content)  # noqa: S314 - test data
    result = root.find(NS + container)
    assert result is not None, answer.text
    return {
        kind: [dict(e.attrib) for e in result.findall(NS + kind)]
        for kind in ("album", "song", "artist")
    }


def listed(client: SubsonicClient, fmt: Format = "json") -> dict[str, int]:
    """The library's albums (``getAlbumList2``): album ID -> its song count."""
    found = entries(client, "getAlbumList2", {"type": "alphabeticalByName", "size": 500}, fmt)
    return {str(a["id"]): int(a["songCount"]) for a in found["album"]}


def synced(client: SubsonicClient, fmt: Format = "json") -> set[str]:
    """The library's songs (an empty-query ``search3`` sync)."""
    params = {"query": "", "artistCount": 0, "albumCount": 0, "songCount": 500}
    return {str(s["id"]) for s in entries(client, "search3", params, fmt)["song"]}


def shuffled(client: SubsonicClient, fmt: Format = "json") -> set[str]:
    return {str(s["id"]) for s in entries(client, "getRandomSongs", {"size": 500}, fmt)["song"]}


def searched(client: SubsonicClient, term: str, fmt: Format = "json") -> list[dict[str, Any]]:
    params = {"query": term, "artistCount": 5, "albumCount": 5, "songCount": 50}
    songs: list[dict[str, Any]] = entries(client, "search3", params, fmt)["song"]
    return songs


def choose(
    library: Library, refs: list[str], *, saved: bool, user: str = "", profile: str = "library"
) -> str:
    """A hand change of these catalog songs on the Collection page, in ``profile``; its ID
    (for Undo)."""
    owner = user or library.owner

    async def change() -> str:
        collection = library.world.services.collection
        assert collection is not None
        operation = await collection.prepare(
            owner,
            "1",
            Query(view="all", scope="song", origin="catalog"),
            action="save" if saved else "remove",
            selected=["catalog:" + ref for ref in refs],
            request_key="reasons-" + secrets.token_hex(8),
            profile_id=profile,
        )
        await collection.tick()
        await collection.approve(owner, operation)
        for _ in range(10):
            await collection.tick()
            if (await collection.operation(owner, operation))["state"] == "done":
                return operation
        raise AssertionError(await collection.operation(owner, operation))

    return library.world.server.call(change)


def undo(library: Library, operation: str, user: str = "") -> None:
    owner = user or library.owner

    async def back() -> None:
        collection = library.world.services.collection
        assert collection is not None
        ident = await collection.undo(owner, operation)
        for _ in range(10):
            await collection.tick()
            if (await collection.operation(owner, ident))["state"] == "done":
                return
        raise AssertionError(await collection.operation(owner, ident))

    library.world.server.call(back)


def refs(release: CatalogRelease) -> list[str]:
    return [str(t.ref) for t in release.tracks]


def history_mock(world: DeliveryWorld) -> None:
    """A synthetic listening history whose similar songs are the discovery mix's."""
    service = world.services.playlists
    assert service

    async def install() -> None:
        await service.history.http.aclose()

        def response(request: httpx.Request) -> httpx.Response:
            method = request.url.params["method"]
            if method == "user.getRecentTracks":
                body: dict[str, Any] = {
                    "recenttracks": {
                        "@attr": {"totalPages": "1", "total": "1", "perPage": "200", "page": "1"},
                        "track": [
                            {
                                "artist": {"#text": "Invented seed artist"},
                                "name": "Invented seed",
                                "album": {"#text": "Seed release"},
                                "date": {"uts": str(int(time.time()) - 86400)},
                            }
                        ],
                    }
                }
            elif method in ("track.getTopTags", "artist.getTopTags", "album.getTopTags"):
                body = {"toptags": {"tag": []}}
            elif method == "track.getSimilar":
                body = {
                    "similartracks": {
                        "track": [
                            {"name": s.title, "artist": {"name": s.artist}, "match": "1"}
                            for s in MIXED
                        ]
                    }
                }
            else:
                song = next((s for s in MIXED if s.title == request.url.params["track"]), None)
                body = {
                    "track": {
                        "duration": str(song.duration_ms if song else 0),
                        "album": {"title": GENERATED.title if song else "Seed release"},
                    }
                }
            return httpx.Response(200, json=body)

        service.history.http = httpx.AsyncClient(transport=httpx.MockTransport(response))
        service.history.pace = AsyncLimiter(10000, 1)

    world.server.call(install)


@pytest.fixture(scope="module")
def library(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[Library]:
    nd = navidrome_factory(env={"ND_ENABLESHARING": "true"})  # for an app's share
    write_album(nd.music, OWNED)
    write_album(nd.music, OWNED_ONLY)
    nd.scan(full=True)
    ids = {user: nd.create_user(user, PASSWORD) for user in (SECOND, ANALYZER, WHOLE)}
    ids |= {user: nd.create_user(user, PASSWORD) for user in ACTION_ACCOUNTS}
    catalog = Replay().catalog()
    searchable = [*IMPORTED.tracks, *GENERATED.tracks]

    async def search(term: str, limit: int = 20) -> SearchResults:
        folded = term.casefold()
        return SearchResults(songs=tuple(s for s in searchable if s.title.casefold() in folded))

    catalog.search = search  # type: ignore[method-assign]
    with delivery_world(
        nd, tmp_path_factory.mktemp("reasons"), catalog=catalog, real_audio_accounts=[ANALYZER]
    ) as world:
        world.app.dashboard.attempts.limit = 10000
        native = nd.client()
        found = native.ok("search3", {"query": OWNED.title, "artistCount": 0, "songCount": 0})
        [album_id] = [a["id"] for a in found["searchResult3"]["album"]]
        engine = world.services.engine

        async def filled() -> None:
            album = await engine.owned_album(album_id)
            links = {t.ref: album.songs[t.number - 1]["id"] for t in FILLED.tracks[:2]}
            await engine.materialize(FILLED, owned_album_id=album_id, links=links)

        world.server.call(filled)
        for release in (
            FAVORITE, AT_NAVIDROME, SECOND_CHOICE, HAND_PICK, COMPILATION, *ACTION_RELEASES
        ):  # fmt: skip
            world.materialize(release)
        # A placeholder of the completed album with its audio delivered.
        addon = world.addon("Reasons source")
        world.add_source(addon)
        for track in (FILLED.tracks[2], MIXED[0], DOWNLOADED.tracks[0]):
            assert track.isrc is not None
            addon.add(FakeTrack(isrc=track.isrc, audio=world.audio(track.title)))
        # The playlists: an import of one catalog song, a discovery mix of three others.
        history_mock(world)
        browser = Browser(world.server.base_url)
        try:
            assert browser.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
            connected = browser.submit(
                "playlists",
                {
                    "backend": "none",
                    "history_user": "invented-history",
                    "history_key": "invented-history-key-907",
                    "history_source": "manual",
                    **LASTFM_SOURCES,
                },
                "playlists/connection",
            )
            assert connected.status_code == 303, connected.text
            imported = IMPORTED.tracks[0]
            ident, run = submit(
                (world, browser),
                csv=f"artist,title,album,version\n{imported.artist},{imported.title},"
                f"{IMPORTED.title},\n",
            )
            published = browser.submit(f"playlists/import/{ident}", {"action": "publish"})
            assert published.status_code == 303, published.text
            result = wait_state(world, run, ("published", "failed", "uncertain"))
            assert result["state"] == "published", result
            create_mix(world, browser)
        finally:
            browser.close()
        # From now on the catalog also finds the completed album's songs (in the library).
        searchable.extend(FILLED.tracks)
        owner = prepare_collection(nd, world.server)  # the library index, with all of them
        second = prepare_collection(nd, world.server, user=SECOND, password=PASSWORD)
        prepare_collection(nd, world.server, user=WHOLE, password=PASSWORD)
        everything = [
            *refs(FILLED)[2:],
            *refs(IMPORTED),
            *refs(GENERATED),
            *refs(FAVORITE),
            *refs(AT_NAVIDROME),
            *refs(SECOND_CHOICE),
            *refs(HAND_PICK),
            *refs(COMPILATION),
            *(ref for release in ACTION_RELEASES for ref in refs(release)),
        ]
        select_catalog(nd, world.server, everything, user=WHOLE, password=PASSWORD)
        albums = {
            a["name"]: a["id"]
            for a in native.ok("getAlbumList2", {"type": "alphabeticalByName", "size": 500})[
                "albumList2"
            ]["album"]
        }
        songs = {
            title: [s["id"] for s in native.ok("getAlbum", {"id": ident})["album"]["song"]]
            for title, ident in albums.items()
        }
        assert len(songs[FILLED.title]) == len(FILLED.tracks)

        async def linked() -> dict[str, str]:
            rows = await world.services.store.fetchall("SELECT track_ref, song_id FROM track_links")
            return {str(r["track_ref"]): str(r["song_id"]) for r in rows}

        links = world.server.call(linked)
        downloaded = world.client().request("download", {"id": links[str(FILLED.tracks[2].ref)]})
        assert downloaded.status_code == 200 and downloaded.content[:4] == b"fLaC"
        lib = Library(
            world,
            owner,
            albums,
            songs,
            links,
            links[str(FILLED.tracks[2].ref)],
            [*songs[OWNED_ONLY.title], *songs[FILLED.title][:2]],
            second,
            ids | {ADMIN_USER: owner},
        )
        yield lib
        for c in lib.clients:
            c.close()


# The originals (shared until import ownership is reviewed): every account's imports, and
# what each account's Your library holds at the start.
ORIGINALS = (FILLED.title, OWNED_ONLY.title)


def all_titles() -> tuple[str, ...]:
    """The albums in the owner's Your library at the start: those of its original files.
    (Its imported playlist and its discovery mix bring nothing in.)"""
    return ORIGINALS


def artists(client: SubsonicClient) -> set[str]:
    index = ok(client, "getArtists")["artists"].get("index") or []
    return {str(a["id"]) for i in index for a in i.get("artist") or []}


@pytest.mark.parametrize("fmt", ["json", "xml"])
def test_every_song_of_every_album_in_your_library_is_listed_found_and_shuffled(
    library: Library, fmt: Format
) -> None:
    client = library.client()
    wanted = {library.albums[t]: len(library.songs[t]) for t in all_titles()}
    listing = entries(client, "getAlbumList2", {"type": "alphabeticalByName", "size": 500}, fmt)
    assert {str(a["id"]): int(a["songCount"]) for a in listing["album"]} == wanted
    songs = library.all_songs(*all_titles())
    assert synced(client, fmt) == songs
    assert shuffled(client, fmt) == songs  # placeholders without audio too
    # The artist index lists the artists of these albums, and no other.
    assert artists(client) == {str(a["artistId"]) for a in listing["album"]}
    for title in all_titles():
        album = ok(client, "getAlbum", {"id": library.albums[title]})["album"]
        assert [s["id"] for s in album["song"]] == library.songs[title]
        found = searched(client, title, fmt)
        ids = [s["id"] for s in found]
        assert set(library.songs[title]) <= set(ids), title
        assert len(ids) == len(set(ids))
    # The Collection page counts the same library.
    collection = library.world.services.collection
    assert collection is not None

    async def counted() -> int:
        assert collection is not None
        listing = await collection.browse(
            library.owner,
            "1",
            Query(pool="personal", view="saved", scope="song"),
            profile_id="library",
        )
        return int(listing["total"])

    assert library.world.server.call(counted) == len(songs)


@pytest.mark.parametrize("fmt", ["json", "xml"])
def test_imported_and_generated_playlists_bring_nothing_in_and_are_found_once_and_play(
    library: Library, fmt: Format
) -> None:
    client = library.client()
    for title in (GENERATED.title, IMPORTED.title):
        assert library.albums[title] not in listed(client, fmt)
        assert not library.all_songs(title) & synced(client, fmt)
        assert not library.all_songs(title) & shuffled(client, fmt)
    mixed = MIXED[0]
    found = searched(client, mixed.title, fmt)
    named = [s["id"] for s in found if s["title"] == mixed.title]
    assert named == [f"sh.tr.demo.{mixed.ref.id}"]  # its catalog entry, once
    # A song in Your library - a placeholder of the completed album - is found as the
    # library's, with no catalog entry beside it; the imported playlist's song once.
    answers = [found]
    song = FILLED.tracks[4]
    found = searched(client, song.title, fmt)
    assert [s["id"] for s in found if s["title"] == song.title] == [library.native[str(song.ref)]]
    answers.append(found)
    found = searched(client, IMPORTED.tracks[0].title, fmt)
    assert len([s for s in found if s["title"] == IMPORTED.tracks[0].title]) == 1
    answers.append(found)
    for answer in answers:
        keys = [(s["title"], s.get("artist")) for s in answer]
        assert len(keys) == len(set(keys))
    played = client.request("stream", {"id": named[0]})
    assert played.status_code == 200 and played.content[:4] == b"fLaC"
    assert not library.all_songs(GENERATED.title) & synced(client)  # a stream adds nothing


def test_a_favorite_song_keeps_that_song_and_a_favorite_album_the_whole_album(
    library: Library,
) -> None:
    client = library.client()
    album, songs = library.albums[FAVORITE.title], library.all_songs(FAVORITE.title)
    one = library.native[str(FAVORITE.tracks[3].ref)]
    assert album not in listed(client)
    client.ok("star", {"id": one})
    try:
        # The song alone; the album lists keep to the albums kept as albums, and the album
        # page stays complete.
        assert one in synced(client) and one in shuffled(client)
        assert songs & synced(client) == {one}
        assert album not in listed(client) and album not in listed(client, "xml")
        page = ok(client, "getAlbum", {"id": album})["album"]
        assert [s["id"] for s in page["song"]] == library.songs[FAVORITE.title]
        # Every album with a song kept: its album is listed too.
        library.album_list(ADMIN_USER, "any")
        try:
            assert album in listed(client) and album in listed(client, "xml")
            # A catalog album counts the songs kept of it.
            assert listed(client)[album] == listed(client, "xml")[album] == 1
            assert songs & synced(client) == {one}
        finally:
            library.album_list(ADMIN_USER, "whole")
    finally:
        client.ok("unstar", {"id": one})
    assert album not in listed(client)
    assert not songs & synced(client)
    # The album itself favorited, by its catalog ID: whole.
    client.ok("star", {"albumId": f"sh.al.demo.{FAVORITE.ref.id}"})
    try:
        assert listed(client)[album] == len(FAVORITE.tracks)
        assert songs <= synced(client) and songs <= shuffled(client)
    finally:
        client.ok("unstar", {"albumId": f"sh.al.demo.{FAVORITE.ref.id}"})
    assert album not in listed(client) and not songs & synced(client)
    # Taken back, a favorite leaves an album that has another reason.
    owned = library.songs[FILLED.title][0]
    client.ok("star", {"id": owned})
    client.ok("unstar", {"id": owned})
    assert listed(client)[library.albums[FILLED.title]] == len(FILLED.tracks)


def test_a_favorite_artist_shows_in_the_artist_index_and_brings_no_music(
    library: Library,
) -> None:
    client = library.client()
    page = ok(client, "getAlbum", {"id": library.albums[FAVORITE.title]})["album"]
    artist = str(page["artistId"])
    before_songs, before_albums = synced(client), listed(client)
    assert artist not in artists(client)
    client.ok("star", {"artistId": artist})
    try:
        assert artist in artists(client)
        assert synced(client) == before_songs and listed(client) == before_albums
        # Every album with a song kept: the artists of the songs kept, so not this one.
        library.album_list(ADMIN_USER, "any")
        try:
            assert artist not in artists(client)
        finally:
            library.album_list(ADMIN_USER, "whole")
    finally:
        client.ok("unstar", {"artistId": artist})
    assert artist not in artists(client)


def indexed(client: SubsonicClient) -> set[str]:
    index = ok(client, "getIndexes")["indexes"].get("index") or []
    return {str(a["id"]) for i in index for a in i.get("artist") or []}


def found_artists(client: SubsonicClient, name: str) -> set[str]:
    params = {"query": name, "albumCount": 0, "songCount": 0}
    answer = ok(client, "search3", params)["searchResult3"]
    return {str(a["id"]) for a in answer.get("artist") or []}


@pytest.mark.parametrize("release", [IMPORTED, COMPILATION], ids=["collaboration", "compilation"])
def test_a_favorite_artist_credited_only_on_songs_is_listed_and_found(
    library: Library, release: CatalogRelease
) -> None:
    """An artist only credited on songs (with the album artist, or on a compilation's
    song) and in no album the account keeps: favorited, it is in both artist indexes and
    found, read again from what was kept too; with every album with a song kept, not."""
    client = library.client()
    direct = library.world.nd.client()
    page = direct.ok("getAlbum", {"id": library.albums[release.title]})["album"]
    credited = {
        str(a["id"]): str(a["name"])
        for song in page["song"]
        for a in song.get("artists") or []
        if str(a["id"]) != str(page["artistId"])
    }
    assert credited, "Navidrome credits the songs' own artists"
    artist, name = sorted(credited.items())[0]
    assert artist not in artists(client) | indexed(client)
    client.ok("star", {"artistId": artist})
    try:
        for _ in range(2):  # (the second read from what the first kept)
            assert artist in artists(client) and artist in indexed(client)
            assert artist in found_artists(client, name)
        library.album_list(ADMIN_USER, "any")
        try:
            assert artist not in artists(client) | indexed(client)
        finally:
            library.album_list(ADMIN_USER, "whole")
    finally:
        client.ok("unstar", {"artistId": artist})
    assert artist not in artists(client) | indexed(client)


def test_a_favorite_made_at_navidrome_counts_after_the_next_read_of_favorites(
    library: Library,
) -> None:
    reasons = library.world.services.reasons
    assert reasons is not None
    client = library.client()
    album = library.albums[AT_NAVIDROME.title]
    direct = library.world.nd.client()
    assert album not in listed(client)
    interval = reasons.interval

    async def often(seconds: float) -> None:
        assert reasons is not None
        reasons.interval = seconds
        reasons._due.clear()

    library.world.server.call(lambda: often(0.2))
    try:
        direct.ok("star", {"albumId": album})  # past Shijhon
        deadline = time.monotonic() + 15
        while album not in listed(client):
            assert time.monotonic() < deadline, "the favorite was not learned"
            time.sleep(0.3)
        assert listed(client)[album] == len(AT_NAVIDROME.tracks)
        direct.ok("unstar", {"albumId": album})
        deadline = time.monotonic() + 15
        while album in listed(client):
            assert time.monotonic() < deadline, "the taken back favorite was not learned"
            time.sleep(0.3)
    finally:
        direct.ok("unstar", {"albumId": album})
        library.world.server.call(lambda: often(interval))


def test_an_explicit_removal_wins_over_every_reason(library: Library) -> None:
    client = library.client()
    filled = FILLED.tracks[6]
    gone = library.native[str(filled.ref)]
    removal = choose(library, [str(filled.ref)], saved=False)
    try:
        assert gone not in synced(client) and gone not in shuffled(client)
        assert library.albums[FILLED.title] in listed(client)
        assert synced(client) >= library.all_songs(FILLED.title) - {gone}
        album = ok(client, "getAlbum", {"id": library.albums[FILLED.title]})["album"]
        assert gone in [s["id"] for s in album["song"]]  # the album page stays complete
    finally:
        undo(library, removal)
    assert gone in synced(client)
    # A favorite album removed: it stays out.
    removed = choose(library, refs(FAVORITE), saved=False)
    client.ok("star", {"albumId": library.albums[FAVORITE.title]})
    try:
        assert library.albums[FAVORITE.title] not in listed(client)
        assert not library.all_songs(FAVORITE.title) & synced(client)
    finally:
        client.ok("unstar", {"albumId": library.albums[FAVORITE.title]})
        undo(library, removed)


def test_a_hand_addition_brings_its_album_and_undo_takes_it_out(library: Library) -> None:
    client = library.client()
    album = library.albums[HAND_PICK.title]
    added = choose(library, [str(HAND_PICK.tracks[0].ref)], saved=True)
    try:
        assert listed(client)[album] == len(HAND_PICK.tracks)
    finally:
        undo(library, added)
    assert album not in listed(client)
    assert not library.all_songs(HAND_PICK.title) & synced(client)


def test_another_account_has_its_own_reasons(library: Library) -> None:
    owner, second = library.client(), library.client(SECOND, PASSWORD)
    shared = (FILLED.title, OWNED_ONLY.title)  # the library's originals are shared
    owner.ok("star", {"albumId": library.albums[FAVORITE.title]})
    second.ok("star", {"albumId": library.albums[SECOND_CHOICE.title]})
    try:
        assert listed(second) == {library.albums[t]: len(library.songs[t]) for t in shared} | {
            library.albums[SECOND_CHOICE.title]: len(SECOND_CHOICE.tracks)
        }
        assert library.albums[SECOND_CHOICE.title] not in listed(owner)
        assert library.albums[FAVORITE.title] in listed(owner)
    finally:
        owner.ok("unstar", {"albumId": library.albums[FAVORITE.title]})
        second.ok("unstar", {"albumId": library.albums[SECOND_CHOICE.title]})
    assert library.albums[SECOND_CHOICE.title] not in listed(second)


def test_an_account_that_gets_real_audio_only_is_unchanged(library: Library) -> None:
    analyzer = library.client(ANALYZER, PASSWORD)
    real = {*library.owned, library.delivered}
    assert synced(analyzer) == real
    assert listed(analyzer) == {
        library.albums[FILLED.title]: 3,
        library.albums[OWNED_ONLY.title]: len(OWNED_ONLY.tracks),
    }
    found = searched(analyzer, MIXED[0].title)
    assert not [s for s in found if s["id"].startswith("sh.")]


@pytest.mark.parametrize("fmt", ["json", "xml"])
def test_an_account_whose_library_is_the_whole_library_gets_navidrome_s_lists(
    library: Library, fmt: Format
) -> None:
    whole = library.client(WHOLE, PASSWORD)
    direct = library.world.nd.client(WHOLE, PASSWORD)
    assert listed(whole, fmt) == listed(direct, fmt)
    assert synced(whole, fmt) == synced(direct, fmt)
    assert shuffled(whole, fmt) == synced(direct, fmt)


def test_a_custom_library_holds_what_it_was_made_with(library: Library) -> None:
    client = library.client()
    collection = library.world.services.collection
    assert collection is not None

    async def custom() -> str:
        assert collection is not None
        return await collection.create_profile(library.owner, "Made from Your library")

    profile = library.world.server.call(custom)
    library.use(ADMIN_USER, profile)
    album = library.albums[FAVORITE.title]
    try:
        assert synced(client) == library.all_songs(*all_titles())
        client.ok("star", {"albumId": album})  # a favorite changes Your library, not the copy
        assert synced(client) == library.all_songs(*all_titles())
    finally:
        client.ok("unstar", {"albumId": album})
        library.use(ADMIN_USER, "library")
    assert synced(client) == library.all_songs(*all_titles())


def test_the_collection_page_says_what_your_library_holds(library: Library) -> None:
    browser = Browser(library.world.server.base_url)
    try:
        assert browser.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
        page = browser.get("collection")
    finally:
        browser.close()
    assert page.status_code == 200, page.text
    help_text = re.search(r"<summary>How libraries work</summary>(.*?)</details>", page.text, re.S)
    assert help_text is not None
    said = " ".join(re.sub(r"<[^>]+>", "", help_text.group(1)).split())
    assert (
        "Your library holds what you keep: the music you import, the songs you favorite, the"
        " albums you favorite and the albums you add" in said
    )
    assert "Playing, rating and putting music into playlists add nothing to it" in said
    for gone in ("Original imported library", "Shijhon library", "All:"):
        assert gone not in said


def titles_on(browser: Browser, **params: str) -> list[str]:
    """The album titles the Collection page lists with these filters (its first page)."""
    page = browser.get("collection?" + urlencode({"scope": "album", **params}))
    assert page.status_code == 200, page.text
    return [
        html.unescape(t) for t in re.findall(r'<h3 id="collection-item-\d+">(.*?)</h3>', page.text)
    ]


def test_the_collection_page_filters_show_and_source(library: Library) -> None:
    browser = Browser(library.world.server.base_url)
    try:
        assert browser.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
        page = browser.get("collection")
        assert page.status_code == 200
        text = page.text
        for label in (
            "In this library",
            "Not in this library",
            "Recently played",
            "Everything on the server",
        ):
            assert f">{label}</option>" in text
        for label in ("Any", "Imported", "From the catalog"):
            assert f">{label}</option>" in text
        assert "Your apps show <strong>Your library</strong>." in text
        assert "Used in my apps" in text and "All music on this server" not in text
        # In this library: the library's whole albums.
        assert set(titles_on(browser, profile_id="library")) == set(all_titles())
        # Not in this library: what the account collected that the library lacks - the
        # playlists' albums are the owner's, another account's play is not.
        unsaved = set(titles_on(browser, profile_id="library", show="unsaved"))
        assert {GENERATED.title, IMPORTED.title} <= unsaved
        assert not unsaved & {PLAYED.title, SECOND_CHOICE.title, *all_titles()}
        # Everything on the server: also music only other accounts collected.
        everything = titles_on(browser, profile_id="library", show="server")
        assert PLAYED.title in everything and SECOND_CHOICE.title in everything
        # Source: imported files (and songs an import was linked to), or the catalog.
        imported = set(titles_on(browser, profile_id="library", show="server", origin="imported"))
        assert imported == set(ORIGINALS)
        catalog = titles_on(browser, profile_id="library", show="server", origin="catalog")
        assert OWNED_ONLY.title not in catalog and PLAYED.title in catalog
        assert FILLED.title in catalog  # the songs Shijhon added to complete it
    finally:
        browser.close()


def test_a_real_app_s_library_sequence_lists_every_album_of_its_songs(library: Library) -> None:
    """The library requests a real app made (from its request log, credentials left
    out): it counts the albums by probing single-album pages, reads the album
    lists, the artists and its songs through Navidrome's own API, opens an album and
    favorites a catalog song by its catalog ID. Every album with a song in the song
    listing is in every album listing, before and after; and two searches sent together
    that differ only in a parameter Navidrome ignores are both answered (neither is
    canceled as an outdated typing step)."""
    world = library.world
    app = SubsonicClient(world.server.base_url, ADMIN_USER, ADMIN_PASSWORD, client="Listening app")
    library.clients.append(app)

    def albums(method: str, params: dict[str, Any]) -> set[str]:
        return {str(a["id"]) for a in entries(app, method, params, "json")["album"]}

    listings = [
        ("getAlbumList2.view", {"type": "alphabeticalByName", "size": 50, "offset": 0}),
        ("getAlbumList2.view", {"type": "alphabeticalByName", "size": 5000, "offset": 0}),
        ("getAlbumList2.view", {"type": "newest", "size": 50, "offset": 0}),
        ("getAlbumList2.view", {"type": "random", "size": 20, "offset": 0}),
        ("getAlbumList2.view", {"type": "byYear", "fromYear": 0, "toYear": 3000, "size": 500}),
        ("getAlbumList.view", {"type": "alphabeticalByName", "size": 500}),
        ("search3.view", {"query": "", "artistCount": 0, "albumCount": 500, "songCount": 0}),
    ]
    login = httpx.post(
        world.server.base_url + "/auth/login",
        json={"username": ADMIN_USER, "password": ADMIN_PASSWORD},
        timeout=10,
    )
    native = {"x-nd-authorization": "Bearer " + login.json()["token"]}

    def native_rows(resource: str) -> list[dict[str, Any]]:
        deadline = time.monotonic() + 20
        while True:
            answer = httpx.get(
                world.server.base_url + "/api/" + resource,
                params={"_start": 0, "_end": 500, "_sort": "title" if resource == "song"
                        else "name", "_order": "ASC", "missing": "false"},
                headers=native,
                timeout=10,
            )  # fmt: skip
            if answer.status_code != 503 or time.monotonic() > deadline:
                break
            time.sleep(0.1)
        assert answer.status_code == 200, answer.text
        rows: list[dict[str, Any]] = answer.json()
        return rows

    def invariant() -> set[str]:
        songs = native_rows("song")
        of_songs = {str(s["albumId"]) for s in songs}
        sync = entries(app, "search3.view", {"query": "", "artistCount": 0, "albumCount": 0,
                                             "songCount": 500}, "json")["song"]  # fmt: skip
        assert {str(s["albumId"]) for s in sync} == of_songs
        for method, params in listings:
            assert albums(method, params) == of_songs, (method, params)
        assert {str(a["id"]) for a in native_rows("album")} == of_songs
        # The album count, as the app finds it: single-album pages until one is empty.
        for offset in (1000, 500, 250, 125, 62, 31, 15, 7, 3, 1, 2):
            page = albums("getAlbumList2.view", {"type": "alphabeticalByName", "size": 1,
                                                 "offset": offset})  # fmt: skip
            assert len(page) == (1 if offset < len(of_songs) else 0), offset
        return of_songs

    before = invariant()
    assert before == {library.albums[t] for t in all_titles()}
    album = library.albums[IMPORTED.title]
    assert len(ok(app, "getAlbum.view", {"id": album})["album"]["song"]) == len(IMPORTED.tracks)
    ok(app, "getAlbumInfo2.view", {"id": album})
    assert invariant() == before
    # Two searches at once, one with a parameter Navidrome does not read, answered
    # directly and then prepared (as results of 500 or more are): the second arrives
    # while the first one's lists are still being prepared, and joins them.
    written = world.services.written
    assert written is not None and written.query_index is not None
    term = {"query": "Oren Garrow Slow Voices", "artistCount": 30, "albumCount": 30,
            "songCount": 50}  # fmt: skip
    index = written.query_index

    def until(check: Any) -> None:
        deadline = time.monotonic() + 10
        while not check():
            assert time.monotonic() < deadline, "the searches did not wait together"
            time.sleep(0.01)

    def waiters(built: list[str], count: int) -> bool:
        return len(built) == 3 and all(len(index.waiting.get(k, ())) == count for k in built)

    for prepared in (False, True):
        hold = threading.Event()
        with (
            prepared_searches(index, hold=hold) if prepared else nullcontext([]) as built,
            ThreadPoolExecutor(2) as pool,
        ):
            skip = {**term, "appSkipExternal": "true"}
            try:
                first = pool.submit(app.request, "search3.view", skip)
                if prepared:  # its three kinds are being prepared when the second arrives
                    until(lambda: waiters(built, 1))
                else:
                    time.sleep(0.05)
                second = pool.submit(app.request, "search3.view", term)
                if prepared:  # and it waits for the same three
                    until(lambda: waiters(built, 2))
            finally:
                hold.set()
            answers = [first.result(), second.result()]
        assert [a.status_code for a in answers] == [200, 200], [a.text[:200] for a in answers]
        found = [{s["id"] for s in a.json()["subsonic-response"]["searchResult3"]["song"]}
                 for a in answers]  # fmt: skip
        # (The imported playlist's album is not in the library: its catalog entry.)
        assert found[0] == found[1] and f"sh.tr.demo.{IMPORTED.tracks[1].ref.id}" in found[0]
        assert len(built) == len(set(built)) == (3 if prepared else 0)
    # A catalog album favorited by its catalog ID comes into every listing.
    favorite = f"sh.al.demo.{FAVORITE.ref.id}"
    assert ok(app, "star.view", {"albumId": favorite})["status"] == "ok"
    try:
        assert invariant() == before | {library.albums[FAVORITE.title]}
    finally:
        ok(app, "unstar.view", {"albumId": favorite})
    assert invariant() == before
    # A favorite song alone holds for every album with a song kept (with the albums kept
    # as albums, the default, its album stays out of the album lists by the owner's
    # choice).
    library.album_list(ADMIN_USER, "any")
    song = f"sh.tr.demo.{FAVORITE.tracks[2].ref.id}"
    assert ok(app, "star.view", {"id": song})["status"] == "ok"
    try:
        assert invariant() == before | {library.albums[FAVORITE.title]}
    finally:
        ok(app, "unstar.view", {"id": library.native[str(FAVORITE.tracks[2].ref)]})
        library.album_list(ADMIN_USER, "whole")
    assert invariant() == before


# --- what each app action brings in: nothing (Listen and Rate) -------------------------


def wait_for(check: Any, seconds: float = 20) -> None:
    """Until ``check()`` holds: the kept actions are recorded beside the request."""
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline, "the kept action was not recorded"
        time.sleep(0.2)


def unchanged(library: Library, user: str, release: CatalogRelease) -> None:
    """Once ``user``'s action on ``release`` is recorded, its library is as at the start,
    in both album-list settings."""
    wait_for(lambda: library.collected(user, release))
    client = library.client(user, PASSWORD)
    for setting in ("whole", "any"):
        library.album_list(user, setting)
        try:
            for fmt in ("json", "xml"):
                assert listed(client, fmt) == library.whole(*ORIGINALS), (setting, fmt)
            assert not library.all_songs(release.title) & synced(client)
        finally:
            library.album_list(user, "whole")


def played_titles(library: Library, user: str) -> set[str]:
    """The album titles of the Collection page's Recently played for ``user``."""
    browser = Browser(library.world.server.base_url)
    try:
        assert browser.sign_in(user, PASSWORD).status_code == 303
        return set(titles_on(browser, show="played"))
    finally:
        browser.close()


def test_a_play_or_a_stream_brings_nothing_in_and_a_play_is_recently_played(
    library: Library,
) -> None:
    player = library.client(PLAYER, PASSWORD)
    # Streamed without a play reported, opened, looked up, searched: nothing at all.
    streamed = player.request("stream", {"id": f"sh.tr.demo.{MIXED[0].ref.id}"})
    assert streamed.status_code == 200 and streamed.content[:4] == b"fLaC"
    ok(player, "getAlbum", {"id": library.albums[BROWSED.title]})
    ok(player, "getSong", {"id": library.native[str(BROWSED.tracks[0].ref)]})
    for fmt in ("json", "xml"):
        searched(player, BROWSED.title, fmt)
        assert listed(player, fmt) == library.whole(*ORIGINALS)
    assert played_titles(library, PLAYER) == set()
    # A play the app reports: recorded as a play, not kept.
    ok(player, "scrobble", {"id": library.native[str(PLAYED.tracks[1].ref)], "submission": "true"})
    unchanged(library, PLAYER, PLAYED)
    assert played_titles(library, PLAYER) == {PLAYED.title}
    # The apps' recently and often played album lists are Navidrome's: by plays.
    album = library.albums[PLAYED.title]
    for kind in ("recent", "frequent"):
        for method, container in (("getAlbumList2", "albumList2"), ("getAlbumList", "albumList")):
            answer = ok(player, method, {"type": kind, "size": 50})[container]
            assert album in {str(a["id"]) for a in answer.get("album") or []}, (kind, method)
    assert album not in listed(player)
    # Kept, it leaves Recently played; another account's play is not this one's.
    player.ok("star", {"albumId": library.albums[PLAYED.title]})
    try:
        assert played_titles(library, PLAYER) == set()
    finally:
        player.ok("unstar", {"albumId": library.albums[PLAYED.title]})
    assert played_titles(library, PLAYER) == {PLAYED.title}
    assert played_titles(library, RATER) == set()


ACTIONS = {
    "rating": (RATER, RATED, "setRating", {"rating": "4"}),
    "playlist": (LISTER, LISTED, "createPlaylist", {"name": "Made in an app"}),
    "bookmark": (MARKER, MARKED, "createBookmark", {"position": "1000"}),
}


@pytest.mark.parametrize("action", sorted(ACTIONS))
def test_an_app_s_rating_playlist_or_bookmark_brings_nothing_in(
    library: Library, action: str
) -> None:
    user, release, method, params = ACTIONS[action]
    client = library.client(user, PASSWORD)
    song = library.native[str(release.tracks[0].ref)]
    key = "songId" if method == "createPlaylist" else "id"
    ok(client, method, {**params, key: song})
    unchanged(library, user, release)


def test_a_song_added_to_an_app_s_playlist_brings_nothing_in(library: Library) -> None:
    client = library.client(ADDER, PASSWORD)
    made = ok(client, "createPlaylist", {"name": "Empty at first"})["playlist"]["id"]
    song = library.native[str(ADDED.tracks[1].ref)]
    ok(client, "updatePlaylist", {"playlistId": made, "songIdToAdd": song})
    unchanged(library, ADDER, ADDED)


def test_a_download_brings_nothing_in(library: Library) -> None:
    client = library.client(DOWNLOADER, PASSWORD)
    song = library.native[str(DOWNLOADED.tracks[0].ref)]
    downloaded = client.request("download", {"id": song})
    assert downloaded.status_code == 200 and downloaded.content[:4] == b"fLaC"
    unchanged(library, DOWNLOADER, DOWNLOADED)


def test_taking_a_favorite_back_takes_out_what_it_brought(library: Library) -> None:
    fan = library.client(FAN, PASSWORD)
    one = library.native[str(FAVED.tracks[0].ref)]
    album = library.albums[FAVED.title]
    fan.ok("star", {"id": one})
    fan.ok("star", {"albumId": album})
    try:
        assert listed(fan) == library.whole(*ORIGINALS, FAVED.title)
        fan.ok("unstar", {"albumId": album})
        assert listed(fan) == library.whole(*ORIGINALS)  # the song stays, alone
        assert library.all_songs(FAVED.title) & synced(fan) == {one}
    finally:
        fan.ok("unstar", {"id": one})
        fan.ok("unstar", {"albumId": album})
    assert listed(fan) == library.whole(*ORIGINALS)
    assert not library.all_songs(FAVED.title) & synced(fan)


def test_audio_prepared_on_the_downloads_page_brings_nothing_in(library: Library) -> None:
    world = library.world
    service = world.services.downloads
    assert service is not None
    owner = library.ids[PREPARER]
    song = library.native[str(PREPARED.tracks[0].ref)]
    # A playlist made at Navidrome itself: only the preparation is Shijhon's to see.
    made = world.nd.client(PREPARER, PASSWORD).ok(
        "createPlaylist", {"name": "To prepare", "songId": song}
    )["playlist"]["id"]
    # The dashboard sign-in saves the authorization Downloads uses: no password again.
    browser = Browser(world.server.base_url)
    try:
        assert browser.sign_in(PREPARER, PASSWORD).status_code == 303
    finally:
        browser.close()

    async def prepare() -> None:
        assert service is not None
        await service.prepare(owner, PREPARER, made)

    world.server.call(prepare)
    unchanged(library, PREPARER, PREPARED)


@pytest.mark.parametrize("fmt", ["json", "xml"])
def test_a_hand_removal_wins_over_a_favorite_album(library: Library, fmt: Format) -> None:
    client = library.client()
    album = library.albums[GENERATED.title]
    client.ok("star", {"albumId": album})
    gone = library.native[str(GENERATED.tracks[1].ref)]
    removal = choose(library, [str(GENERATED.tracks[1].ref)], saved=False)
    try:
        assert gone not in synced(client, fmt) and gone not in shuffled(client, fmt)
        assert album in listed(client, fmt)
        page = ok(client, "getAlbum", {"id": album})["album"]
        assert gone in [s["id"] for s in page["song"]]  # the album page stays complete
        undo(library, removal)
        assert gone in synced(client, fmt)
    finally:
        client.ok("unstar", {"albumId": album})
    assert album not in listed(client, fmt)


# --- playlist additions larger than one request ------------------------------------------


def test_an_accepted_playlist_of_501_entries_is_recorded_and_brings_nothing_in(
    library: Library,
) -> None:
    """Navidrome accepts a playlist of 501 entries (here one song, 501 times); the
    account's activity is recorded, and its library stays as it was."""
    client = library.client(BIG, PASSWORD)
    song = library.native[str(BIG_LISTED.tracks[0].ref)]
    made = ok(client, "createPlaylist", [("name", "Large invented playlist")]
              + [("songId", song)] * 501)  # fmt: skip
    assert made["playlist"]["songCount"] == 501
    unchanged(library, BIG, BIG_LISTED)


def test_a_native_website_addition_of_501_songs_is_recorded_and_brings_nothing_in(
    library: Library,
) -> None:
    """On the native website: an addition larger than one request confirms is kept and
    recorded once Navidrome added every song."""
    world = library.world
    client = library.client(NATIVE_BIG, PASSWORD)
    song = library.native[str(NATIVE_LISTED.tracks[1].ref)]
    login = world.nd.login(NATIVE_BIG, PASSWORD)
    headers = {"x-nd-authorization": "Bearer " + login["token"]}
    made = client.http.post(
        client.base_url + "/api/playlist", headers=headers, json={"name": "Website playlist"}
    ).json()
    added = client.http.post(
        client.base_url + "/api/playlist/" + made["id"] + "/tracks",
        headers=headers,
        json={"ids": [song] * 501},
    )
    assert added.status_code == 200 and added.json()["added"] == 501
    unchanged(library, NATIVE_BIG, NATIVE_LISTED)


def test_a_playback_report_and_a_share_bring_nothing_in(library: Library) -> None:
    reporter = library.client(REPORTER, PASSWORD)
    song = library.native[str(REPORTED.tracks[0].ref)]
    ok(reporter, "reportPlayback",
       {"mediaId": song, "mediaType": "song", "positionMs": "0", "state": "playing"})  # fmt: skip
    unchanged(library, REPORTER, REPORTED)
    assert played_titles(library, REPORTER) == {REPORTED.title}
    sharer = library.client(SHARER, PASSWORD)
    ok(sharer, "createShare", {"id": library.albums[SHARED.title]})
    unchanged(library, SHARER, SHARED)

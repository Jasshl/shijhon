"""Suite J (continued) - radio: similar songs and similar artists.

getSimilarSongs and getSimilarSongs2 of a song, album or artist - of the catalog's or of
the library's, by its own ID or by the catalog ID of an item in the library -, and the
similarArtist list of an artist's getArtistInfo(2), in JSON and XML. Last.fm (a stand-in
here) says what is similar, asked with the Last.fm key the caller connected for discovery
mixes: an artist and a title, no account. A song the library has is the library's own
entry, the others are catalog songs like search results; none twice, up to the count. For
a library item, Navidrome's own answer fills up a short radio after those songs, and the
rest of a library artist's info stays Navidrome's. It is a view: lists are saved like
discographies (an old one answers at once and is refreshed in the background), a radio's
wait is bounded (the other views' budget) and ends with what is known so far, an artist's
info does not wait for its similar artists at all, nothing is asked while a client walks
pages, and whenever nothing can be shown - no key, the setting off, Last.fm or the catalog
failing - the answer is the one from before: Navidrome's own answer.
"""

from __future__ import annotations

import json
import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any

import anyio
import httpx
import pytest
from aiolimiter import AsyncLimiter
from pydantic import SecretStr

from shijhon.catalog.model import release_from_data
from shijhon.config import ListenBrainzSettings
from shijhon.delivery import pacing
from shijhon.matching.normalize import fold
from shijhon.playlists.model import Connection
from shijhon.views import additions as additions_module
from shijhon.views import radio as radio_module
from shijhon.views.bursts import Bursts
from shijhon.views.radio import Radio
from tests.acceptance.test_J_contract import check
from tests.conftest import NavidromeFactory
from tests.harness import xsd
from tests.harness.collection import prepare_collection
from tests.harness.dashboard import Browser
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.fake_lastfm import KEY, FakeLastFm
from tests.harness.fake_listenbrainz import TOKEN as FAKE_TOKEN
from tests.harness.fake_listenbrainz import FakeListenBrainz
from tests.harness.library import Album, Track, write_album
from tests.harness.logs import collected
from tests.harness.navidrome import ADMIN_PASSWORD, ADMIN_USER
from tests.harness.replay import Replay, fixture
from tests.harness.subsonic import SubsonicClient
from tests.harness.xsd import same_data

HOST = {"host": "music.test"}
METHODS = (("getSimilarSongs", "similarSongs"), ("getSimilarSongs2", "similarSongs2"))


def item(name: str) -> str:
    return str(fixture(name)["path"]).split("/")[1]


def songs_of(search: str, artist: str) -> dict[str, dict[str, Any]]:
    """The songs a recorded search has of an artist, by title (the first of each)."""
    found: dict[str, dict[str, Any]] = {}
    for song in fixture(search)["body"]["songs"]:
        if song["artist"] == artist:
            found.setdefault(song["title"], song)
    return found


def sid(song: dict[str, Any]) -> str:
    return f"sh.tr.demo.{song['ref']['id']}"


TERMS = {
    name: str(fixture(name)["params"]["term"])
    for name in ("search-anniversary", "search-ep", "search-covers", "search-soundtrack")
}
BAND, BAND_ID = "BrokenMeadow", item("artist-band")
BAND_SONGS = songs_of("search-anniversary", BAND)
FAIRBANKS = songs_of("search-ep", "Jonah Fairbanks")
PRESCOTT = songs_of("search-covers", "Silas Prescott")
OKAFOR, OKAFOR_ID = "Uma Okafor", item("artist-composer")
OKAFOR_SONGS = songs_of("search-soundtrack", OKAFOR)
SOUNDTRACK = fixture("album-soundtrack-expanded")["body"]  # in the library: placeholders
PLACED = {t["ref"]["id"] for t in SOUNDTRACK["tracks"]}
# The library owns this recording of the catalog's (the same ISRC).
OWNED_SONG = FAIRBANKS["Golden Rivers"]
OWNED = Album(
    "Jonah Fairbanks", "Own Rivers", (Track("Golden Rivers", 1, isrc=OWNED_SONG["isrc"]),)
)
# Another recording of a catalog song, under its artist and title (a live take: other
# length and ISRC): never the catalog's song in a radio.
OTHER_TAKE = Album(
    "Silas Prescott", "Live Rooms", (Track("Glass Stones", 1, seconds=4.0, isrc="ZZOTHER00001"),)
)
# An artist the library has whose song the catalog does not have, and a compilation.
KESSEL = "Mira Kessel"
ONLY_OURS = Album(KESSEL, "Attic Hours", (Track("Low Ceiling", 1),))
COMPILATION = Album(
    "Various Artists",
    "Summer Mix",
    (
        Track("Night Bus", 1, artists=(OKAFOR,)),
        Track("Paper Kites", 2, artists=(KESSEL,)),
        Track("Harbor Lamps", 3, artists=("Silas Prescott",)),
        Track("Night Bus (Reprise)", 4, artists=(OKAFOR,)),
    ),
    compilation=True,
)
# Compilations credited to a curator: of two performers, and of one.
CURATED = Album(
    "DJ Marlow",
    "Marlow Selects",
    (Track("Late Train", 1, artists=(OKAFOR,)), Track("Rooftops", 2, artists=(KESSEL,))),
    compilation=True,
)
# A song credited to a joined text that Navidrome keeps as one artist and no catalog
# confirms: its first name is a catalog artist, its second is not.
JOINED = f"{OKAFOR}, Kael Tarrow"
JOINED_SONG = Album(JOINED, "Shared Lanterns", (Track("Lantern Duet", 1),))
ONE_PERFORMER = Album(
    "DJ Marlow",
    "Marlow After Hours",
    (Track("Owl Hour", 1, artists=(OKAFOR,)), Track("Owl Hour II", 2, artists=(OKAFOR,))),
    compilation=True,
)
# A song's radio starts here: a duo's song whose title names a featured artist.
SEED = fixture("song-duo-feat")["body"]
SEED_ID = f"sh.tr.demo.{SEED['ref']['id']}"
DUO, FIRST = SEED["artist"], "ÉMILE BRØNN 2"  # the credit, and its first artist
FIRST_ID = item("artist-diacritic")
A_PLACED = next(s for s in OKAFOR_SONGS.values() if s["ref"]["id"] in PLACED)
# What Last.fm lists as similar to it, the most similar first.
# Enough different lead artists to exercise long lists under song radio's cap.
PEERS = [(f"Radio Trio {n // 2}", f"The Crossing {n}") for n in range(44)]
NEXT = [(BAND, "Distant"), *PEERS[:7]]
NEXT_IDS = [sid(BAND_SONGS["Distant"]), *(f"sh.tr.demo.peer{n}" for n in range(7))]
SIMILAR = [
    (BAND, "Burning Engines"),
    ("Jonah Fairbanks", "Golden Rivers"),  # the library owns it
    ("Nobody Known", "No Such Song"),  # not in the catalog
    (OKAFOR, A_PLACED["title"]),  # a placeholder in the library
    ("Silas Prescott", "Glass Stones"),
    (BAND, "Burning Engines (Remastered)"),  # the first one's recording again
    *NEXT,
]
EXPECTED = [
    sid(BAND_SONGS["Burning Engines"]),
    "owned",
    "placed",
    sid(PRESCOTT["Glass Stones"]),
    *NEXT_IDS,
]
# Another song, of which Last.fm lists little: its artist's radio fills it up.
THIN = fixture("song-feat-album-version")["body"]
THIN_ID = f"sh.tr.demo.{THIN['ref']['id']}"
VERSIONS = "Open Lanterns (Faded 3)"  # three recordings of it, each with its own ISRC
OKAFOR_TOP = list(OKAFOR_SONGS.values())[:7]
# What Last.fm lists as similar to library songs: the owned one (its own recording at the
# catalog listed second) and the placeholder (none of its artist's songs).
OWN_SIMILAR = [
    (BAND, "Burning Engines"),
    ("Jonah Fairbanks", "Golden Rivers"),  # the song itself, as the catalog has it
    (OKAFOR, A_PLACED["title"]),  # a placeholder in the library
    ("Silas Prescott", "Glass Stones"),
    *NEXT,
]
OWN_EXPECTED = [
    sid(BAND_SONGS["Burning Engines"]),
    "placed",
    sid(PRESCOTT["Glass Stones"]),
    *NEXT_IDS,
]
PLACED_SIMILAR = [
    (BAND, "Burning Engines"),
    ("Silas Prescott", "Glass Stones"),
    *NEXT,
]
PLACED_EXPECTED = [
    sid(BAND_SONGS["Burning Engines"]),
    sid(PRESCOTT["Glass Stones"]),
    *NEXT_IDS,
]


@pytest.fixture(scope="module")
def replay() -> Replay:
    replay = Replay()
    for n, (artist, title) in enumerate(PEERS):
        song = {
            "ref": {"catalog": "demo", "id": f"peer{n}"},
            "title": title,
            "artist": artist,
            "duration_ms": 180000,
            "album": {"catalog": "demo", "id": f"record{n // 2}"},
            "album_title": artist,
            "artist_refs": [{"catalog": "demo", "id": f"trio{n // 2}"}],
        }
        replay.searches[f"{artist} {title}".lower()] = {"body": {"songs": [song]}}
    for artist, title in SIMILAR:
        search = {
            BAND: "search-anniversary",
            "Jonah Fairbanks": "search-ep",
            OKAFOR: "search-soundtrack",
            "Silas Prescott": "search-covers",
        }.get(artist)
        if search:
            replay.aliases[f"{artist} {title}".lower()] = TERMS[search]
    replay.aliases[BAND.lower()] = TERMS["search-anniversary"]
    versions = str(fixture("search-single-vs-album")["params"]["term"])
    replay.aliases[f"{THIN['artist']} {VERSIONS}".lower()] = versions
    replay.aliases[FIRST.lower()] = str(fixture("search-duo")["params"]["term"])
    replay.aliases[OKAFOR.lower()] = TERMS["search-soundtrack"]
    # The catalog's top songs of an artist the library has too.
    path = f"artists/{OKAFOR_ID}/top-songs"
    replay.by_path[path] = {"path": path, "body": OKAFOR_TOP}
    return replay


@pytest.fixture(scope="module")
def lastfm() -> FakeLastFm:
    lastfm = FakeLastFm()
    # Last.fm knows the song without its title's "(feat. ...)", by its first artist.
    lastfm.tracks[(FIRST, "Amber 2")] = SIMILAR
    # ... a song the catalog has several recordings of under one title: the original.
    lastfm.tracks[(THIN["artist"], THIN["title"])] = [
        ("Silas Prescott", "Glass Stones"),
        (THIN["artist"], VERSIONS),
    ]
    lastfm.artists[BAND] = [OKAFOR, "Nobody Known", BAND, "Various Artists"]
    lastfm.artists[FIRST] = [OKAFOR, FIRST, BAND, "Nobody Known", "Various Artists"]
    lastfm.artists["Oren Garrow"] = [BAND]
    # Library items: the owned song (the catalog's recording of it listed too), the
    # placeholder, and the placeholder's artist.
    lastfm.tracks[("Jonah Fairbanks", "Golden Rivers")] = OWN_SIMILAR
    lastfm.tracks[(OKAFOR, A_PLACED["title"])] = PLACED_SIMILAR
    lastfm.artists[OKAFOR] = [BAND, "Nobody Known", "Jonah Fairbanks"]
    # A catalog song whose most similar song only the library has.
    lastfm.tracks[(BAND, "Distant")] = [(KESSEL, "Low Ceiling"), (BAND, "Burning Engines")]
    return lastfm


@pytest.fixture(scope="module")
def world(
    navidrome_factory: NavidromeFactory,
    tmp_path_factory: pytest.TempPathFactory,
    replay: Replay,
    lastfm: FakeLastFm,
) -> Iterator[DeliveryWorld]:
    nd = navidrome_factory()
    for album in (OWNED, ONLY_OURS, COMPILATION, CURATED, ONE_PERFORMER, OTHER_TAKE, JOINED_SONG):
        write_album(nd.music, album)
    nd.scan(full=True)
    nd.create_user("listener", "invented-listener-password")  # connects no Last.fm key
    with delivery_world(nd, tmp_path_factory.mktemp("radio"), catalog=replay.catalog()) as w:
        w.materialize(release_from_data(SOUNDTRACK))
        nd.scan()
        prepare_collection(nd, w.server)
        playlists = w.services.playlists
        assert playlists is not None
        users = nd.native("GET", "user").json()
        admin = next(u["id"] for u in users if u["userName"] == ADMIN_USER)

        async def connect() -> None:
            await playlists.repo.connect(
                Connection(
                    user_id=admin,
                    username=ADMIN_USER,
                    token=SecretStr("invented-token"),
                    salt=SecretStr("invented-salt"),
                    history_key=SecretStr(KEY),
                )
            )
            await playlists.history.http.aclose()
            playlists.history.http = httpx.AsyncClient(transport=lastfm.transport())

        w.server.call(connect)
        # ListenBrainz is off here but for the tests that turn it on (``listenbrainz``).
        listening = w.services.listenbrainz
        assert listening is not None
        listening.settings = ListenBrainzSettings(enabled=False)
        # The tests read a radio's order; varied picks (on by default) are tested apart.
        assert w.services.radio is not None
        w.services.radio.varied = False
        yield w


@pytest.fixture
def listenbrainz(world: DeliveryWorld, radio: Radio) -> Iterator[FakeListenBrainz]:
    """ListenBrainz on, as a test says, for the test (it knows nothing otherwise)."""
    listening = world.services.listenbrainz
    assert listening is not None
    fake = FakeListenBrainz()
    before = listening.http

    async def use(http: httpx.AsyncClient, enabled: bool) -> None:
        listening.http = http
        listening.settings = ListenBrainzSettings(enabled=enabled)
        listening.resting_until = 0.0
        for kept in (listening._exact, listening._songs, listening._artists):
            kept.clear()
        for cache in (
            listening._metadata,
            listening._search,
            listening._similar_songs,
            listening._artist_ids,
            listening._similar_artists,
        ):
            cache.cache_clear()

    world.server.call(lambda: use(httpx.AsyncClient(transport=fake.transport()), True))
    yield fake
    world.server.call(lambda: use(before, False))
    assert until(lambda: not radio._enriching, 10)  # (none left behind for the next test)


@pytest.fixture
def client(world: DeliveryWorld) -> Iterator[SubsonicClient]:
    c = world.client(headers=HOST, client="Radio")
    yield c
    c.close()


@pytest.fixture
def radio(world: DeliveryWorld) -> Radio:
    radio = world.services.radio
    assert radio is not None
    radio.resting_until = radio.listening_resting_until = radio.lastfm_resting_until = 0.0
    return radio


@pytest.fixture
def radio_log() -> Iterator[list[str]]:
    with collected("shijhon.views.radio") as lines:
        yield lines


def similar(client: SubsonicClient, method: str = "getSimilarSongs2", **params: Any) -> list[Any]:
    element = dict(METHODS)[method]
    found: list[Any] = client.ok(method, params)[element].get("song", [])
    return found


def empty(world: DeliveryWorld, method: str, fmt: str = "json") -> bytes:
    """Navidrome's own empty answer: its owned song has no similar songs either."""
    direct = world.nd.client(headers=HOST, client="Radio")
    return direct.request(method, {"id": native_song(world)}, fmt=fmt).content  # type: ignore[arg-type]


def native_song(world: DeliveryWorld) -> str:
    found = world.nd.client().ok("search3", {"query": "Golden Rivers", "artistCount": 0})
    songs = [s for s in found["searchResult3"]["song"] if s["artist"] == "Jonah Fairbanks"]
    return str(songs[0]["id"])


def placed_song(world: DeliveryWorld) -> str:
    async def read() -> str:
        row = await world.services.store.fetchone(
            "SELECT song_id FROM track_links WHERE track_ref = ?",
            [f"demo:{A_PLACED['ref']['id']}"],
        )
        assert row is not None
        return str(row["song_id"])

    return world.server.call(read)


def saved_at(world: DeliveryWorld, key: str) -> float | None:
    async def read() -> float | None:
        row = await world.services.store.fetchone(
            "SELECT fetched_at FROM discographies WHERE key = ?", [key]
        )
        return float(row["fetched_at"]) if row else None

    return world.server.call(read)


def saved_refs(world: DeliveryWorld, key: str) -> list[str]:
    async def read() -> list[str]:
        row = await world.services.store.fetchone(
            "SELECT releases FROM discographies WHERE key = ?", [key]
        )
        assert row is not None
        return [str(song["ref"]["id"]) for song in json.loads(row["releases"])]

    return world.server.call(read)


def forget(world: DeliveryWorld, *keys: str) -> None:
    """The lists as never saved, and the catalog's answers as never cached."""

    async def delete() -> None:
        for key in keys:  # (and the lists made with ListenBrainz, or without Last.fm)
            for ending in ("", radio_module.WITH_LISTENBRAINZ, radio_module.WITHOUT_LASTFM):
                await world.services.store.execute(
                    "DELETE FROM discographies WHERE key = ?", [key + ending]
                )

    world.server.call(delete)
    clear_cache(world)


def clear_cache(world: DeliveryWorld) -> None:
    cache = world.services.catalog
    assert cache is not None
    for lookup in (cache.top_songs, cache.search, cache._song):  # type: ignore[attr-defined]
        lookup.cache_clear()


def until(done: Callable[[], bool], seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while not done() and time.monotonic() < deadline:
        time.sleep(0.05)
    return done()


SONG_KEY = f"demo.xx:radio:song:demo:{SEED['ref']['id']}"
LISTENING_KEY = SONG_KEY + radio_module.WITHOUT_LASTFM
LISTENING_BOTH_KEY = SONG_KEY + radio_module.WITH_LISTENBRAINZ
BAND_KEY = "demo.xx:radio:artist:brokenmeadow"
BAND_SIMILAR_KEY = "demo.xx:radio:similar:brokenmeadow"


# --- a song's radio ---------------------------------------------------------------------


def test_a_catalog_song_s_radio_is_what_lastfm_lists_as_the_library_and_the_catalog_have_it(
    world: DeliveryWorld, client: SubsonicClient, lastfm: FakeLastFm, radio_log: list[str]
) -> None:
    songs = similar(client, id=SEED_ID)
    expected = [
        {"owned": native_song(world), "placed": placed_song(world)}.get(e, e) for e in EXPECTED
    ]
    # Last.fm's order; the song not in the catalog and the recording listed twice left out.
    assert [s["id"] for s in songs] == expected
    assert check("song", songs) == (2, len(expected) - 2)  # Navidrome's keys and types
    # A song the library has is the library's own entry for the caller.
    for native in (native_song(world), placed_song(world)):
        own = client.ok("getSong", {"id": native})["song"]
        assert next(s for s in songs if s["id"] == native) == own
    # A catalog song is the entry a search shows, and it opens.
    first = songs[0]
    search = client.ok("search3", {"query": TERMS["search-anniversary"], "songCount": 50})
    shown = next(s for s in search["searchResult3"]["song"] if s["id"] == first["id"])
    assert first == shown
    assert client.ok("getSong", {"id": first["id"]})["song"]["title"] == "Burning Engines"
    assert client.ok("getArtist", {"id": first["artistId"]})["artist"]["name"] == BAND
    # Last.fm was asked for the song as the catalog names it first, then without its
    # title's qualifiers and by its first artist; it got names and the key, no account.
    asked = lastfm.asked("track.getSimilar")
    assert [(r["artist"], r["track"]) for r in asked] == [
        (DUO, SEED["title"]),
        (DUO, "Amber 2"),
        (FIRST, SEED["title"]),
        (FIRST, "Amber 2"),
    ]
    for request in lastfm.requests:
        assert request["api_key"] == KEY
        assert set(request) <= {"api_key", "method", "format", "autocorrect", "artist", "track",
                                "limit"}  # fmt: skip
    # The saved list holds each recording once, and never the song itself.
    refs = saved_refs(world, SONG_KEY)
    assert len(refs) == len(expected) and len(set(refs)) == len(refs)
    assert SEED["ref"]["id"] not in refs
    # The log tells of the request without a name of it.
    lines = [line for line in radio_log if line.startswith("getSimilarSongs2 ")]
    assert lines and "a catalog song" in lines[0]
    logged = " ".join(radio_log).lower()
    assert not any(name.lower() in logged for name in (BAND, "amber", "émile", "prescott"))


def test_the_count_and_both_methods(client: SubsonicClient) -> None:
    whole = [s["id"] for s in similar(client, id=SEED_ID)]
    assert [s["id"] for s in similar(client, id=SEED_ID, count=3)] == whole[:3]
    assert [s["id"] for s in similar(client, "getSimilarSongs", id=SEED_ID, count=5)] == whole[:5]
    assert len(similar(client, id=SEED_ID, count=500)) == len(whole)  # no more than there are
    assert [s["id"] for s in similar(client, id=SEED_ID, count="many")] == whole  # the default


@pytest.mark.parametrize(("method", "element"), METHODS)
def test_the_same_songs_in_xml(client: SubsonicClient, method: str, element: str) -> None:
    params = {"id": SEED_ID, "count": 4}
    as_json = client.request(method, params, fmt="json").json()["subsonic-response"]
    as_xml = client.request(method, params, fmt="xml")
    assert as_xml.headers["content-type"] == "application/xml" and xsd.valid(as_xml.content)
    assert same_data(as_json, ET.fromstring(as_xml.content)) == []  # noqa: S314 - test data
    assert as_xml.content.count(b"<song ") == 4 and f"<{element}>".encode() in as_xml.content


def test_a_list_is_saved_and_answers_without_lastfm_or_the_catalog(
    world: DeliveryWorld, client: SubsonicClient, replay: Replay, lastfm: FakeLastFm
) -> None:
    songs = similar(client, id=SEED_ID)
    assert songs and saved_at(world, SONG_KEY) is not None
    clear_cache(world)
    before, sent = replay.api_requests, len(lastfm.requests)
    replay.failing["search"], lastfm.status = 503, 503
    try:
        assert similar(client, id=SEED_ID) == songs
        time.sleep(0.5)  # (a refresh behind the answer would have asked by now)
    finally:
        replay.failing.clear()
        lastfm.status = 200
    # (The seed itself is the catalog's cached song: nothing asked at all.)
    assert replay.api_requests == before and len(lastfm.requests) == sent

    async def age() -> None:
        await world.services.store.execute(
            "UPDATE discographies SET fetched_at = 0 WHERE key = ?", [SONG_KEY]
        )

    world.server.call(age)
    lastfm.delay = 1.0
    try:
        started = time.monotonic()
        assert similar(client, id=SEED_ID) == songs
        assert time.monotonic() - started < 0.8  # the old list at once
        assert until(lambda: (saved_at(world, SONG_KEY) or 0) > 0, 10)  # refreshed behind it
    finally:
        lastfm.delay = 0.0
    assert len(lastfm.requests) > sent


# --- when nothing can be shown: the answer from before ----------------------------------


@pytest.mark.parametrize("fmt", ["json", "xml"])
def test_without_a_key_or_with_the_setting_off_the_answer_is_navidrome_s_empty_one(
    world: DeliveryWorld, client: SubsonicClient, lastfm: FakeLastFm, radio: Radio, fmt: str
) -> None:
    sent = len(lastfm.requests)
    listener = SubsonicClient(
        world.server.base_url, "listener", "invented-listener-password", headers=HOST,
        client="Radio",
    )  # fmt: skip
    try:
        for method, _ in METHODS:
            # A saved list is there, but this account connected no Last.fm key.
            ours = listener.request(method, {"id": SEED_ID}, fmt=fmt)  # type: ignore[arg-type]
            assert ours.status_code == 200 and ours.content == empty(world, method, fmt)
            radio.enabled = False
            try:
                off = client.request(method, {"id": SEED_ID}, fmt=fmt)  # type: ignore[arg-type]
            finally:
                radio.enabled = True
            assert off.content == empty(world, method, fmt)
            for ident in (SEED_ID, THIN_ID):  # (the second: no list saved yet)
                none = client.request(method, {"id": ident, "count": 0}, fmt=fmt)  # type: ignore[arg-type]
                assert none.content == empty(world, method, fmt)
    finally:
        listener.close()
    assert len(lastfm.requests) == sent


def test_without_a_lastfm_key_the_radio_is_listenbrainz_s_saved_apart(
    world: DeliveryWorld,
    client: SubsonicClient,
    lastfm: FakeLastFm,
    listenbrainz: FakeListenBrainz,
    radio: Radio,
) -> None:
    listenbrainz.song(FIRST, "Amber 2", SIMILAR)  # by the song's first artist, like Last.fm
    forget(world, LISTENING_KEY)
    similar(client, id=SEED_ID)  # (the list made with Last.fm, saved)
    with_lastfm = saved_refs(world, SONG_KEY)
    sent = len(lastfm.requests)
    listener = SubsonicClient(
        world.server.base_url, "listener", "invented-listener-password", headers=HOST,
        client="Radio",
    )  # fmt: skip
    try:
        songs = similar(listener, id=SEED_ID)
    finally:
        listener.close()
    expected = [
        {"owned": native_song(world), "placed": placed_song(world)}.get(e, e) for e in EXPECTED
    ]
    assert [s["id"] for s in songs] == expected
    assert check("song", songs) == (2, len(expected) - 2)
    # Last.fm was not asked without a key; the list is saved apart from the one made with it.
    assert len(lastfm.requests) == sent
    assert saved_at(world, LISTENING_KEY) is not None
    assert saved_refs(world, SONG_KEY) == with_lastfm
    # Names alone were sent: no account, no token.
    for asked in listenbrainz.requests:
        assert "authorization" not in asked.headers
        assert "listener" not in json.dumps([asked.params, asked.body]).lower()
    # With ListenBrainz off, a caller without a key gets Navidrome's empty answer again.
    listening = world.services.listenbrainz
    assert listening is not None
    settings = listening.settings
    listening.settings = settings.model_copy(update={"enabled": False})
    try:
        listener = SubsonicClient(
            world.server.base_url, "listener", "invented-listener-password", headers=HOST,
            client="Radio",
        )  # fmt: skip
        try:
            off = listener.request("getSimilarSongs2", {"id": SEED_ID})
        finally:
            listener.close()
    finally:
        listening.settings = settings
    assert off.content == empty(world, "getSimilarSongs2")


def test_listenbrainz_failing_without_a_key_never_holds_lastfm_s_radio(
    world: DeliveryWorld,
    client: SubsonicClient,
    listenbrainz: FakeListenBrainz,
    radio: Radio,
) -> None:
    listenbrainz.status = 503
    forget(world, LISTENING_KEY, SONG_KEY)
    listener = SubsonicClient(
        world.server.base_url, "listener", "invented-listener-password", headers=HOST,
        client="Radio",
    )  # fmt: skip
    try:
        alone = listener.request("getSimilarSongs2", {"id": SEED_ID})
    finally:
        listener.close()
    assert alone.content == empty(world, "getSimilarSongs2")
    assert saved_at(world, LISTENING_KEY) is None  # a failure is not saved
    assert radio.listening_resting_until > 0 and radio.resting_until == 0.0
    expected = [
        {"owned": native_song(world), "placed": placed_song(world)}.get(e, e) for e in EXPECTED
    ]
    assert [s["id"] for s in similar(client, id=SEED_ID)] == expected
    assert saved_at(world, SONG_KEY) is not None


def as_listener(world: DeliveryWorld) -> list[Any]:
    """The seed's radio for the account that connected no Last.fm key."""
    listener = SubsonicClient(
        world.server.base_url, "listener", "invented-listener-password", headers=HOST,
        client="Radio",
    )  # fmt: skip
    try:
        return similar(listener, id=SEED_ID)
    finally:
        listener.close()


def test_a_refused_key_gets_what_a_caller_without_a_key_gets_and_is_not_asked_again(
    world: DeliveryWorld,
    client: SubsonicClient,
    lastfm: FakeLastFm,
    listenbrainz: FakeListenBrainz,
    radio: Radio,
) -> None:
    listenbrainz.song(FIRST, "Amber 2", SIMILAR)
    forget(world, LISTENING_KEY, SONG_KEY)
    history = world.services.playlists.history  # type: ignore[union-attr]
    history.refusals.forget(SecretStr(KEY))
    lastfm.refuse = True
    sent = len(lastfm.requests)
    try:
        # The first request learns the refusal and gets ListenBrainz's list at once, as a
        # caller without a key does; no rest for anyone.
        expected = expected_ids(world)
        with collected("shijhon.views.radio") as lines:
            assert [s["id"] for s in similar(client, id=SEED_ID)] == expected
        assert any("the key refused, then" in line for line in lines)
        assert len(lastfm.requests) == sent + 1
        assert history.refusals.refused(SecretStr(KEY))
        assert radio.resting_until == radio.lastfm_resting_until == 0.0
        assert saved_at(world, SONG_KEY) is None and saved_at(world, LISTENING_BOTH_KEY) is None
        # From then on the key's caller gets ListenBrainz's list, as one without a key does.
        assert [s["id"] for s in similar(client, id=SEED_ID)] == expected
        assert saved_at(world, LISTENING_KEY) is not None
        assert [s["id"] for s in as_listener(world)] == expected
        assert similar(client, "getSimilarSongs", id=SEED_ID)
        # Last.fm was not asked again.
        assert len(lastfm.requests) == sent + 1
    finally:
        lastfm.refuse = False
        history.refusals.forget(SecretStr(KEY))


def test_a_caller_who_chose_navidrome_s_own_gets_navidrome_s_answer(
    world: DeliveryWorld,
    client: SubsonicClient,
    lastfm: FakeLastFm,
    listenbrainz: FakeListenBrainz,
    radio: Radio,
) -> None:
    listenbrainz.song(FIRST, "Amber 2", SIMILAR)
    playlists = world.services.playlists
    assert playlists is not None

    async def admin() -> Connection:
        row = await playlists.repo.store.fetchone(
            "SELECT id FROM playlist_owners WHERE username=?", [ADMIN_USER]
        )
        assert row is not None
        found = await playlists.repo.connection(row["id"])
        assert found is not None
        return found

    before = world.server.call(admin)
    assert before.similar_source == "lastfm"  # (a key in use before the choice existed)

    async def choose(source: str) -> None:
        await playlists.repo.connect(before.model_copy(update={"similar_source": source}))

    sent, asked = len(lastfm.requests), len(listenbrainz.requests)
    world.server.call(lambda: choose("navidrome"))
    try:
        for method, _ in METHODS:
            answer = client.request(method, {"id": SEED_ID})
            assert answer.status_code == 200 and answer.content == empty(world, method)
        catalog_artist = info(client, "getArtistInfo2", id=f"sh.ar.demo.{BAND_ID}")
        assert catalog_artist.get("similarArtist", []) == []
        assert len(lastfm.requests) == sent and len(listenbrainz.requests) == asked
    finally:
        world.server.call(lambda: choose("lastfm"))


def test_a_refused_key_without_listenbrainz_rests_nobody(
    world: DeliveryWorld, client: SubsonicClient, lastfm: FakeLastFm, radio: Radio
) -> None:
    forget(world, LISTENING_KEY, SONG_KEY)
    history = world.services.playlists.history  # type: ignore[union-attr]
    history.refusals.forget(SecretStr(KEY))
    lastfm.refuse = True
    try:
        assert similar(client, id=SEED_ID) == []
        assert similar(client, id=SEED_ID) == []  # (ListenBrainz is off: nothing to show)
        assert radio.resting_until == radio.lastfm_resting_until == 0.0
    finally:
        lastfm.refuse = False
        history.refusals.forget(SecretStr(KEY))
    assert similar(client, id=SEED_ID)  # a key Last.fm accepts again is asked again


def test_lastfm_failing_for_a_key_never_holds_the_lists_made_without_it(
    world: DeliveryWorld,
    client: SubsonicClient,
    lastfm: FakeLastFm,
    listenbrainz: FakeListenBrainz,
    radio: Radio,
) -> None:
    listenbrainz.song(FIRST, "Amber 2", SIMILAR)
    forget(world, LISTENING_KEY, LISTENING_BOTH_KEY, SONG_KEY)
    lastfm.status = 503
    try:
        assert similar(client, id=SEED_ID) == []  # the key's caller: Last.fm failed
        assert radio.lastfm_resting_until > 0 and radio.resting_until == 0.0
        # A caller without a key is shown ListenBrainz's list all the same.
        expected = expected_ids(world)
        assert [s["id"] for s in as_listener(world)] == expected
        assert saved_at(world, LISTENING_KEY) is not None
        assert radio.listening_resting_until == 0.0
    finally:
        lastfm.status = 200


# A catalog song only ListenBrainz lists as listened together with the seed.
EXTRA = next(
    title
    for title, song in OKAFOR_SONGS.items()
    if song["ref"]["id"] not in PLACED and (OKAFOR, title) not in SIMILAR
)


def with_extra(ids: list[str]) -> list[str]:
    """The ids of the radio made with Last.fm alone, with ListenBrainz's song second."""
    return [ids[0], sid(OKAFOR_SONGS[EXTRA]), *ids[1:]]


def expected_ids(world: DeliveryWorld) -> list[str]:
    return [{"owned": native_song(world), "placed": placed_song(world)}.get(e, e) for e in EXPECTED]


def test_hidden_items_and_one_star_ratings_apply_only_to_the_caller(
    world: DeliveryWorld,
    client: SubsonicClient,
    listenbrainz: FakeListenBrainz,
    radio: Radio,
    replay: Replay,
) -> None:
    """Two accounts share a cached list, never the choices that filter its answer."""
    listenbrainz.song(FIRST, "Amber 2", SIMILAR)
    forget(world, LISTENING_KEY)
    services = world.services
    assert services.playlists is not None and services.taste is not None
    repo, taste = services.playlists.repo, services.taste
    users = world.nd.native("GET", "user").json()
    owner = next(u["id"] for u in users if u["userName"] == ADMIN_USER)
    before = world.server.call(lambda: repo.connection(owner))
    expected = expected_ids(world)
    rated = placed_song(world)
    assert before is not None
    changes = []
    try:
        shared = before.model_copy(update={"similar_source": "listenbrainz"})
        world.server.call(lambda: repo.connect(shared))
        assert [s["id"] for s in similar(client, id=SEED_ID)] == expected
        at = saved_at(world, LISTENING_KEY)
        assert at is not None
        # A catalog song the library owns, one catalog artist and a catalog album.
        for kind, ident in (
            ("song", sid(OWNED_SONG)),
            ("artist", f"sh.ar.demo.{BAND_ID}"),
            ("album", "sh.al.demo.record0"),
        ):
            change = world.server.call(
                partial(taste.steering.steer, owner, "hide", kind, ident, source="dashboard")
            )
            changes.append(change.id)
        client.ok("setRating", {"id": rated, "rating": "1"})
        world.server.call(taste.logs.flush)
        sent = replay.api_requests
        allowed = [sid(PRESCOTT["Glass Stones"]), *NEXT_IDS[3:]]
        for method, _ in METHODS:
            assert [s["id"] for s in similar(client, method, id=SEED_ID, count=3)] == allowed[:3]
        assert [s["id"] for s in as_listener_of(world, SEED_ID)] == expected
        assert replay.api_requests == sent and saved_at(world, LISTENING_KEY) == at
        world.server.call(
            lambda: taste.steering.set_rating_steering(owner, False, source="dashboard")
        )
        assert [s["id"] for s in similar(client, id=SEED_ID)] == [rated, *allowed]
    finally:
        for change_id in changes:
            world.server.call(partial(taste.steering.undo, owner, change_id, source="dashboard"))
        client.ok("setRating", {"id": rated, "rating": "0"})
        world.server.call(taste.logs.flush)
        world.server.call(
            lambda: taste.steering.set_rating_steering(owner, True, source="dashboard")
        )
        world.server.call(lambda: repo.connect(before))


def test_with_a_key_listenbrainz_is_not_waited_for_and_joins_the_radio_next_time(
    world: DeliveryWorld,
    client: SubsonicClient,
    replay: Replay,
    lastfm: FakeLastFm,
    listenbrainz: FakeListenBrainz,
    radio: Radio,
) -> None:
    replay.aliases[f"{OKAFOR} {EXTRA}".lower()] = TERMS["search-soundtrack"]
    listenbrainz.song(FIRST, "Amber 2", [(OKAFOR, EXTRA)])
    listening = world.services.listenbrainz
    assert listening is not None
    # As fast as with Last.fm alone, ListenBrainz taking seconds to answer. Both are timed
    # with Last.fm's request limit refilled (2 a second, and a radio asks 4 times): the
    # second call would otherwise wait for what the first used, whatever ListenBrainz does.
    history = world.services.playlists.history  # type: ignore[union-attr]
    listening.settings = ListenBrainzSettings(enabled=False)
    forget(world, SONG_KEY)
    history.pace = AsyncLimiter(2, 1)
    started = time.monotonic()
    assert [s["id"] for s in similar(client, id=SEED_ID)] == expected_ids(world)
    alone = time.monotonic() - started
    listening.settings = ListenBrainzSettings(enabled=True, timeout_seconds=10)
    listenbrainz.delay = 2.0
    forget(world, SONG_KEY)
    history.pace = AsyncLimiter(2, 1)
    started = time.monotonic()
    assert [s["id"] for s in similar(client, id=SEED_ID)] == expected_ids(world)
    assert time.monotonic() - started < alone + 0.8  # (ListenBrainz takes 2 s)
    asked = len(lastfm.requests)
    # Saved as made with Last.fm alone; ListenBrainz's part follows in the background...
    assert saved_at(world, SONG_KEY) is not None
    assert until(lambda: saved_at(world, LISTENING_BOTH_KEY) is not None, 20)
    # ... and is in the next radio, without asking Last.fm again.
    assert [s["id"] for s in similar(client, id=SEED_ID)] == with_extra(expected_ids(world))
    assert len(lastfm.requests) == asked
    # Names alone went to ListenBrainz: no account, no token.
    for request in listenbrainz.requests:
        assert "authorization" not in request.headers


def test_a_radio_saved_without_listenbrainz_gets_its_part_in_the_background(
    world: DeliveryWorld,
    client: SubsonicClient,
    replay: Replay,
    lastfm: FakeLastFm,
    listenbrainz: FakeListenBrainz,
    radio: Radio,
) -> None:
    replay.aliases[f"{OKAFOR} {EXTRA}".lower()] = TERMS["search-soundtrack"]
    listenbrainz.song(FIRST, "Amber 2", [(OKAFOR, EXTRA)])
    listening = world.services.listenbrainz
    assert listening is not None
    # A list saved while ListenBrainz was off, as every list saved before it was added.
    listening.settings = ListenBrainzSettings(enabled=False)
    forget(world, SONG_KEY)
    similar(client, id=SEED_ID)
    listening.settings = ListenBrainzSettings(enabled=True)
    asked = len(lastfm.requests)
    # Shown at once as it is; ListenBrainz's part is added behind it.
    assert [s["id"] for s in similar(client, id=SEED_ID)] == expected_ids(world)
    assert until(lambda: saved_at(world, LISTENING_BOTH_KEY) is not None, 20)
    assert [s["id"] for s in similar(client, id=SEED_ID)] == with_extra(expected_ids(world))
    assert len(lastfm.requests) == asked  # nothing asked of Last.fm for it


def test_a_failing_listenbrainz_leaves_lastfm_s_radio_and_is_asked_again_later(
    world: DeliveryWorld,
    client: SubsonicClient,
    replay: Replay,
    listenbrainz: FakeListenBrainz,
    radio: Radio,
) -> None:
    replay.aliases[f"{OKAFOR} {EXTRA}".lower()] = TERMS["search-soundtrack"]
    listenbrainz.song(FIRST, "Amber 2", [(OKAFOR, EXTRA)])
    listenbrainz.status = 503
    forget(world, SONG_KEY)
    assert [s["id"] for s in similar(client, id=SEED_ID)] == expected_ids(world)
    listening = world.services.listenbrainz
    assert listening is not None
    assert until(lambda: listening.resting_until > 0, 10)  # left alone for a while
    assert until(lambda: not radio._enriching, 10)
    assert saved_at(world, LISTENING_BOTH_KEY) is None
    # While it rests: Last.fm's list at once, nothing asked of ListenBrainz.
    asked = len(listenbrainz.requests)
    assert [s["id"] for s in similar(client, id=SEED_ID)] == expected_ids(world)
    assert len(listenbrainz.requests) == asked
    # Back again: the next radio adds its part.
    listenbrainz.status, listening.resting_until = 200, 0.0
    similar(client, id=SEED_ID)
    assert until(lambda: saved_at(world, LISTENING_BOTH_KEY) is not None, 20)
    assert [s["id"] for s in similar(client, id=SEED_ID)] == with_extra(expected_ids(world))


def plain_list_saved(world: DeliveryWorld, client: SubsonicClient) -> None:
    """The seed's radio saved as made with Last.fm alone (as while ListenBrainz was off)."""
    listening = world.services.listenbrainz
    assert listening is not None
    settings = listening.settings
    listening.settings = settings.model_copy(update={"enabled": False})
    forget(world, SONG_KEY)
    similar(client, id=SEED_ID)
    listening.settings = settings


CLIENT = (ADMIN_USER, "Radio")  # (the caller and client name the radio's guards know)


@pytest.mark.parametrize("state", ["radio resting", "catalog resting", "sync"])
def test_listenbrainz_s_part_waits_while_the_radio_is_held(
    world: DeliveryWorld,
    client: SubsonicClient,
    replay: Replay,
    listenbrainz: FakeListenBrainz,
    radio: Radio,
    state: str,
) -> None:
    replay.aliases[f"{OKAFOR} {EXTRA}".lower()] = TERMS["search-soundtrack"]
    listenbrainz.song(FIRST, "Amber 2", [(OKAFOR, EXTRA)])
    plain_list_saved(world, client)
    additions = world.services.additions
    assert additions is not None and radio.sync is not None
    if state == "radio resting":
        radio.resting_until = radio.clock() + 60
    elif state == "catalog resting":
        additions.resting_until = additions.clock() + 60
    else:
        radio.sync._until[CLIENT] = radio.sync.clock() + 60
    try:
        assert [s["id"] for s in similar(client, id=SEED_ID)] == expected_ids(world)
        time.sleep(0.5)  # (a job would have asked ListenBrainz by now)
        assert listenbrainz.requests == [] and not radio._enriching
        assert saved_at(world, LISTENING_BOTH_KEY) is None
    finally:
        radio.resting_until = additions.resting_until = 0.0
        radio.sync._until.pop(CLIENT, None)
    similar(client, id=SEED_ID)  # held no longer: the next request adds it
    assert until(lambda: saved_at(world, LISTENING_BOTH_KEY) is not None, 20)


def test_listenbrainz_s_part_asks_the_catalog_as_background_work_and_not_in_a_sync(
    world: DeliveryWorld,
    client: SubsonicClient,
    replay: Replay,
    listenbrainz: FakeListenBrainz,
    radio: Radio,
) -> None:
    replay.aliases[f"{OKAFOR} {EXTRA}".lower()] = TERMS["search-soundtrack"]
    listenbrainz.song(FIRST, "Amber 2", [(OKAFOR, EXTRA)])
    catalog = radio.catalog
    assert catalog is not None and radio.sync is not None
    asked: list[tuple[str, int | None]] = []
    search = catalog.search

    async def watched(term: str, limit: int = 20) -> Any:
        urgency = pacing.current()
        asked.append((term.lower(), urgency.level if urgency is not None else None))
        return await search(term, limit)

    watched.cache_clear = search.cache_clear  # type: ignore[attr-defined]  (for ``forget``)
    catalog.search = watched  # type: ignore[method-assign]
    try:
        # Made after the radio was made, for the same client: when the client began a sync
        # while ListenBrainz answered, the catalog is not asked for it.
        listenbrainz.delay = 0.5
        forget(world, SONG_KEY)
        assert [s["id"] for s in similar(client, id=SEED_ID)] == expected_ids(world)
        radio.sync._until[CLIENT] = radio.sync.clock() + 60
        assert until(lambda: listenbrainz.asked("/similar-recordings") != [], 10)
        assert until(lambda: not radio._enriching, 10)
        assert saved_at(world, LISTENING_BOTH_KEY) is None
        assert not any(EXTRA.lower() in term for term, _ in asked)
        radio.sync._until.pop(CLIENT, None)
        # Not held: its catalog requests are background work, behind the listeners'.
        listenbrainz.delay = 0.0
        similar(client, id=SEED_ID)
        assert until(lambda: saved_at(world, LISTENING_BOTH_KEY) is not None, 20)
        theirs = [level for term, level in asked if EXTRA.lower() in term]
        assert theirs and set(theirs) == {pacing.WARM}
    finally:
        catalog.search = search  # type: ignore[method-assign]
        radio.sync._until.pop(CLIENT, None)


SEED_CREDIT = radio_module._lead(SEED["artist"])  # how a radio first names the seed


def test_a_corrected_token_brings_listenbrainz_s_part_to_a_saved_radio(
    world: DeliveryWorld,
    client: SubsonicClient,
    replay: Replay,
    listenbrainz: FakeListenBrainz,
    radio: Radio,
) -> None:
    replay.aliases[f"{OKAFOR} {EXTRA}".lower()] = TERMS["search-soundtrack"]
    # Only ListenBrainz's metadata lookup finds the song: it needs a valid token.
    listenbrainz.song(SEED_CREDIT, SEED["title"], [(OKAFOR, EXTRA)], loose=True)
    listening = world.services.listenbrainz
    assert listening is not None
    listening.settings = ListenBrainzSettings(token="invented-wrong-token")
    forget(world, SONG_KEY)
    assert [s["id"] for s in similar(client, id=SEED_ID)] == expected_ids(world)
    assert until(lambda: listenbrainz.asked("/recording-search") != [], 10)
    assert until(lambda: not radio._enriching, 10)
    # Found with a refused token: nothing kept as ListenBrainz's part.
    assert saved_at(world, LISTENING_BOTH_KEY) is None
    listening.settings = ListenBrainzSettings(token=FAKE_TOKEN)
    assert [s["id"] for s in similar(client, id=SEED_ID)] == expected_ids(world)
    assert until(lambda: saved_at(world, LISTENING_BOTH_KEY) is not None, 20)
    assert [s["id"] for s in similar(client, id=SEED_ID)] == with_extra(expected_ids(world))


def test_another_token_forgets_the_radios_made_with_listenbrainz(
    world: DeliveryWorld,
    client: SubsonicClient,
    replay: Replay,
    listenbrainz: FakeListenBrainz,
    radio: Radio,
) -> None:
    replay.aliases[f"{OKAFOR} {EXTRA}".lower()] = TERMS["search-soundtrack"]
    listenbrainz.song(SEED_CREDIT, SEED["title"], [(OKAFOR, EXTRA)], loose=True)
    listening = world.services.listenbrainz
    assert listening is not None
    forget(world, SONG_KEY)
    similar(client, id=SEED_ID)  # without a token ListenBrainz knows nothing of it
    assert until(lambda: saved_at(world, LISTENING_BOTH_KEY) is not None, 20)
    assert [s["id"] for s in similar(client, id=SEED_ID)] == expected_ids(world)
    # A token is entered: the radios made with ListenBrainz are made again.
    listening.settings = ListenBrainzSettings(token=FAKE_TOKEN)
    assert [s["id"] for s in similar(client, id=SEED_ID)] == expected_ids(world)
    assert until(lambda: saved_at(world, LISTENING_BOTH_KEY) is not None, 20)
    assert [s["id"] for s in similar(client, id=SEED_ID)] == with_extra(expected_ids(world))


def test_a_radio_made_again_with_last_fm_alone_forgets_the_one_made_with_both(
    world: DeliveryWorld,
    client: SubsonicClient,
    replay: Replay,
    listenbrainz: FakeListenBrainz,
    radio: Radio,
) -> None:
    replay.aliases[f"{OKAFOR} {EXTRA}".lower()] = TERMS["search-soundtrack"]
    listenbrainz.song(FIRST, "Amber 2", [(OKAFOR, EXTRA)])
    forget(world, SONG_KEY)
    similar(client, id=SEED_ID)
    assert until(lambda: saved_at(world, LISTENING_BOTH_KEY) is not None, 20)
    listening = world.services.listenbrainz
    assert listening is not None

    async def age() -> None:
        await world.services.store.execute(
            "UPDATE discographies SET fetched_at = 0 WHERE key = ?", [LISTENING_BOTH_KEY]
        )
        listening._songs.clear()  # (ListenBrainz's answer no longer known)

    world.server.call(age)
    listening.resting_until = listening.clock() + 60  # its part cannot be added again now
    similar(client, id=SEED_ID)  # the old list at once; made again behind it
    # Made again with Last.fm alone: the list made with both from the older one is gone.
    assert until(lambda: saved_at(world, LISTENING_BOTH_KEY) is None, 20)
    assert (saved_at(world, SONG_KEY) or 0) > 0


def test_similar_artists_get_listenbrainz_s_in_the_background(
    world: DeliveryWorld,
    client: SubsonicClient,
    lastfm: FakeLastFm,
    listenbrainz: FakeListenBrainz,
    radio: Radio,
) -> None:
    titles = [row["title"] for row in fixture("top-songs-band")["body"]]
    listenbrainz.artist(BAND, titles, [FIRST, "Nobody Known"])
    forget(world, BAND_SIMILAR_KEY)
    artist = f"sh.ar.demo.{BAND_ID}"
    assert info(client, "getArtistInfo2", id=artist)["similarArtist"] == []  # (never waits)
    assert until(lambda: saved_at(world, BAND_SIMILAR_KEY + radio_module.WITH_LISTENBRAINZ), 20)
    native = world.nd.client().ok("search3", {"query": OKAFOR, "albumCount": 0, "songCount": 0})
    own = next(a for a in native["searchResult3"]["artist"] if a["name"] == OKAFOR)
    found = info(client, "getArtistInfo2", id=artist)["similarArtist"]
    # Last.fm's first, then ListenBrainz's; the name the catalog does not have left out.
    assert [a["id"] for a in found] == [own["id"], f"sh.ar.demo.{FIRST_ID}"]


def test_a_failing_lastfm_leaves_navidrome_s_empty_answer_and_is_left_alone_for_a_while(
    world: DeliveryWorld, client: SubsonicClient, lastfm: FakeLastFm, radio: Radio
) -> None:
    forget(world, SONG_KEY)
    lastfm.status = 503
    try:
        for method, _ in METHODS[:1]:
            ours = client.request(method, {"id": SEED_ID})
            assert ours.content == empty(world, method)
        assert saved_at(world, SONG_KEY) is None  # a failure is not saved
        sent = len(lastfm.requests)
        assert similar(client, id=SEED_ID) == []  # resting: not asked again
        assert len(lastfm.requests) == sent
    finally:
        lastfm.status = 200
    radio.lastfm_resting_until = 0.0
    assert similar(client, id=SEED_ID)  # asked again, and saved
    assert saved_at(world, SONG_KEY) is not None


def test_a_slow_lastfm_is_waited_for_no_longer_than_the_budget(
    world: DeliveryWorld, client: SubsonicClient, lastfm: FakeLastFm, radio: Radio
) -> None:
    forget(world, SONG_KEY)
    additions = world.services.additions
    assert additions is not None
    budget, additions.budget = additions.budget, 0.4
    lastfm.delay = 1.0
    try:
        started = time.monotonic()
        ours = client.request("getSimilarSongs2", {"id": SEED_ID})
        took = time.monotonic() - started
    finally:
        lastfm.delay = 0.0
        additions.budget = budget
    assert took < 1.2 and ours.content == empty(world, "getSimilarSongs2")
    # The list is made behind the answer: the next request has it.
    assert until(lambda: saved_at(world, SONG_KEY) is not None, 15)
    assert len(similar(client, id=SEED_ID)) == len(EXPECTED)


def test_a_slow_catalog_gives_what_is_known_so_far_and_the_rest_later(
    world: DeliveryWorld,
    client: SubsonicClient,
    replay: Replay,
    lastfm: FakeLastFm,
    radio: Radio,
) -> None:
    forget(world, SONG_KEY)
    additions = world.services.additions
    assert additions is not None
    budget, additions.budget = additions.budget, 2.0
    replay.slow["search"] = 0.3  # two at a time: a few of the songs within the budget
    lastfm.tracks[(DUO, SEED["title"])] = SIMILAR  # (known at once: one request)
    try:
        started = time.monotonic()
        first = similar(client, id=SEED_ID)
        took = time.monotonic() - started
    finally:
        additions.budget = budget
        del lastfm.tracks[(DUO, SEED["title"])]
    try:
        assert took < 2.5 and 0 < len(first) < len(EXPECTED)
        assert saved_at(world, SONG_KEY) is None  # still being made
        assert until(lambda: saved_at(world, SONG_KEY) is not None, 20)
    finally:
        replay.slow.clear()
    whole = similar(client, id=SEED_ID)
    assert len(whole) == len(EXPECTED)
    assert [s["id"] for s in first] == [s["id"] for s in whole][: len(first)]


def test_a_failing_catalog_leaves_the_library_s_songs_or_navidrome_s_empty_answer(
    world: DeliveryWorld, client: SubsonicClient, replay: Replay, radio: Radio
) -> None:
    forget(world, SONG_KEY)
    replay.failing["search"] = 503
    try:
        ours = client.request("getSimilarSongs2", {"id": SEED_ID})
    finally:
        replay.failing.clear()
    # The library's songs are looked up first, without the catalog: those found before the
    # failure are shown, else Navidrome's empty answer is.
    songs = ours.json()["subsonic-response"]["similarSongs2"].get("song", [])
    assert {s["id"] for s in songs} <= {native_song(world), placed_song(world)}
    if not songs:
        assert ours.content == empty(world, "getSimilarSongs2")
    assert saved_at(world, SONG_KEY) is None
    additions = world.services.additions
    assert additions is not None and additions.resting_until == 0.0  # searches go on
    radio.resting_until = 0.0
    assert len(similar(client, id=SEED_ID)) == len(EXPECTED)


def test_jsonp_and_head_get_the_answer_from_before(
    world: DeliveryWorld, client: SubsonicClient, lastfm: FakeLastFm
) -> None:
    sent = len(lastfm.requests)
    direct = world.nd.client(headers=HOST, client="Radio")
    params = {"f": "jsonp", "callback": "cb"}
    own = direct.request("getSimilarSongs2", {"id": native_song(world), **params}, fmt="xml")
    ours = client.request("getSimilarSongs2", {"id": SEED_ID, **params}, fmt="xml")
    assert ours.content == own.content and ours.content.startswith(b"cb(")
    head = client.request("getSimilarSongs2", {"id": SEED_ID}, http_method="HEAD")
    assert head.status_code == 200 and head.content == b""
    assert len(lastfm.requests) == sent


# --- an artist's and an album's radio ------------------------------------------------------


def test_an_artist_s_radio_is_its_top_songs_and_those_of_similar_artists_in_turn(
    world: DeliveryWorld, client: SubsonicClient, replay: Replay, lastfm: FakeLastFm
) -> None:
    band = [f"sh.tr.demo.{row['ref']['id']}" for row in fixture("top-songs-band")["body"]]
    theirs = [song["ref"]["id"] for song in OKAFOR_TOP[: radio_module.THEIR_SONGS]]
    songs = similar(client, id=f"sh.ar.demo.{BAND_ID}")
    ids = [s["id"] for s in songs]
    assert [i for i in ids if i in band] == band  # the artist's own, in the catalog's order
    assert len(ids) == len(band) + len(theirs) and len(set(ids)) == len(ids)
    assert ids[0] == band[0] and ids[2] == band[1]  # in turn
    # The similar artist is one the library has: its songs there are the library's own.
    natives = [s for s in songs if not s["id"].startswith("sh.")]
    placed = [ref for ref in theirs if ref in PLACED]
    assert len(natives) == len(placed) > 0
    assert {s["artist"] for s in natives} == {OKAFOR}
    assert check("song", songs) == (len(natives), len(songs) - len(natives))
    assert [r["artist"] for r in lastfm.asked("artist.getSimilar")] == [BAND]
    assert saved_at(world, BAND_KEY) is not None and saved_at(world, BAND_SIMILAR_KEY) is not None
    # An album's radio is its artist's: the saved list, nothing asked.
    before, sent = replay.api_requests, len(lastfm.requests)
    album = f"sh.al.demo.{item('album-anniversary-standard')}"
    assert [s["id"] for s in similar(client, "getSimilarSongs", id=album)] == ids
    assert len(lastfm.requests) == sent
    assert [r for r in replay.log[before:] if not r.startswith("albums/")] == []


def test_a_song_lastfm_lists_little_for_is_filled_up_with_its_artist_s_radio(
    world: DeliveryWorld, client: SubsonicClient, lastfm: FakeLastFm
) -> None:
    songs = similar(client, id=THIN_ID)
    ids = [s["id"] for s in songs]
    band = [f"sh.tr.demo.{row['ref']['id']}" for row in fixture("top-songs-band")["body"]]
    assert ids[0] == sid(PRESCOTT["Glass Stones"])  # what Last.fm lists comes first
    # Of several recordings under one title, the earliest (as discovery mixes choose).
    titled = [
        s
        for s in fixture("search-single-vs-album")["body"]["songs"]
        if s["title"] == VERSIONS and s["artist"] == THIN["artist"]
    ]
    assert len({s["isrc"] for s in titled}) == len(titled) > 1
    assert ids[1] == sid(min(titled, key=lambda s: s["release_date"]))
    assert ids[2:] == band[:2]  # the similar artist's top songs, up to the song radio cap
    assert THIN_ID not in ids


# --- similar artists ------------------------------------------------------------------------


def info(client: SubsonicClient, method: str, **params: Any) -> dict[str, Any]:
    element = "artistInfo2" if method == "getArtistInfo2" else "artistInfo"
    found: dict[str, Any] = client.ok(method, params)[element]
    return found


FIRST_SIMILAR_KEY = "demo.xx:radio:similar:emilebrønn2"


def similar_saved(world: DeliveryWorld, client: SubsonicClient) -> None:
    """The first artist's similar artists saved: its page asked for once, which answers at
    once and makes them in the background."""
    if saved_at(world, FIRST_SIMILAR_KEY) is None:
        info(client, "getArtistInfo2", id=f"sh.ar.demo.{FIRST_ID}")
        assert until(lambda: saved_at(world, FIRST_SIMILAR_KEY) is not None, 15)


def test_a_catalog_artist_s_similar_artists(
    world: DeliveryWorld, client: SubsonicClient, lastfm: FakeLastFm, radio_log: list[str]
) -> None:
    forget(world, FIRST_SIMILAR_KEY)
    artist = f"sh.ar.demo.{FIRST_ID}"
    asked = len(lastfm.asked("artist.getSimilar"))
    # The first view does not wait for them; they are there from the next view on.
    assert info(client, "getArtistInfo2", id=artist)["similarArtist"] == []
    similar_saved(world, client)
    found = info(client, "getArtistInfo2", id=artist)
    similar_artists = found["similarArtist"]
    native = world.nd.client().ok("search3", {"query": OKAFOR, "albumCount": 0, "songCount": 0})
    own = next(a for a in native["searchResult3"]["artist"] if a["name"] == OKAFOR)
    # The library's artist as the library has it, the catalog's as a search shows it;
    # the name the catalog does not have and the one that names nobody are left out.
    assert [a["id"] for a in similar_artists] == [own["id"], f"sh.ar.demo.{BAND_ID}"]
    assert [a["name"] for a in similar_artists] == [OKAFOR, BAND]
    assert check("artist", similar_artists) == (1, 1)
    assert found["largeImageUrl"]  # the rest of the info as before
    for entry in similar_artists:  # each opens
        assert client.ok("getArtist", {"id": entry["id"]})["artist"]["name"] == entry["name"]
    # getArtistInfo's entries are the plain ones: an ID, a name, a picture.
    plain = info(client, "getArtistInfo", id=artist)["similarArtist"]
    assert [a["id"] for a in plain] == [a["id"] for a in similar_artists]
    assert all(set(a) <= {"id", "name", "coverArt", "artistImageUrl"} for a in plain)
    assert len(info(client, "getArtistInfo2", id=artist, count=1)["similarArtist"]) == 1
    assert info(client, "getArtistInfo2", id=artist, count=0)["similarArtist"] == []
    # Asked once, by the artist's name alone; saved for the other requests.
    assert [r["artist"] for r in lastfm.asked("artist.getSimilar")[asked:]] == [FIRST]
    logged = " ".join(radio_log).lower()
    assert "similar artists" in logged and not any(n.lower() in logged for n in (FIRST, BAND))


@pytest.mark.parametrize("method", ["getArtistInfo", "getArtistInfo2"])
def test_similar_artists_in_xml(world: DeliveryWorld, client: SubsonicClient, method: str) -> None:
    similar_saved(world, client)
    params = {"id": f"sh.ar.demo.{FIRST_ID}"}
    as_json = client.request(method, params, fmt="json").json()["subsonic-response"]
    as_xml = client.request(method, params, fmt="xml")
    assert xsd.valid(as_xml.content)
    assert same_data(as_json, ET.fromstring(as_xml.content)) == []  # noqa: S314 - test data
    assert as_xml.content.count(b"<similarArtist ") == 2


def test_an_artist_s_info_never_waits_for_similar_artists_and_has_them_next_time(
    world: DeliveryWorld,
    client: SubsonicClient,
    lastfm: FakeLastFm,
    radio: Radio,
    radio_log: list[str],
) -> None:
    key = FIRST_SIMILAR_KEY
    forget(world, key)
    artist = f"sh.ar.demo.{FIRST_ID}"
    listener = SubsonicClient(
        world.server.base_url, "listener", "invented-listener-password", headers=HOST,
        client="Radio",
    )  # fmt: skip
    lastfm.delay = 3.0
    try:
        started = time.monotonic()
        answered = info(client, "getArtistInfo2", id=artist)
        took = time.monotonic() - started
        assert answered["similarArtist"] == [] and answered["largeImageUrl"]
        # Not waited for at all (not even the moment it once was): made in the background.
        assert any("list made in the background" in line for line in radio_log)
        assert took < 2.5
        assert until(lambda: saved_at(world, key) is not None, 15)
    finally:
        lastfm.delay = 0.0
    assert len(info(client, "getArtistInfo2", id=artist)["similarArtist"]) == 2
    try:  # an account without a Last.fm key: none, as before
        assert info(listener, "getArtistInfo2", id=artist)["similarArtist"] == []
    finally:
        listener.close()
    radio.enabled = False
    try:
        assert info(client, "getArtistInfo2", id=artist)["similarArtist"] == []
    finally:
        radio.enabled = True


# --- guards, and what stays Navidrome's --------------------------------------------------


def test_nothing_is_asked_while_a_client_asks_for_many_lists_or_walks_pages(
    world: DeliveryWorld, lastfm: FakeLastFm, replay: Replay, radio: Radio
) -> None:
    forget(world, SONG_KEY, BAND_KEY, BAND_SIMILAR_KEY)
    additions = world.services.additions
    assert additions is not None
    previous, radio.sync = radio.sync, Bursts(2, 30.0)
    walker = world.client(headers=HOST, client="walker")
    try:
        assert similar(walker, id=f"sh.ar.demo.{BAND_ID}")  # the first list: made
        sent, before = len(lastfm.requests), replay.api_requests
        assert similar(walker, id=SEED_ID) == []  # the second within the window: a sync
        assert len(lastfm.requests) == sent
        assert [r for r in replay.log[before:] if r.startswith("search")] == []
        assert similar(walker, id=f"sh.ar.demo.{BAND_ID}")  # a saved list still answers
    finally:
        radio.sync = previous
        walker.close()
    # A client walking artist pages: the same.
    pages = Bursts(2, 30.0)
    for page in ("a", "b"):
        pages.note((ADMIN_USER, "pager"), page)
    previous_pages, additions.artist_sync = additions.artist_sync, pages
    pager = world.client(headers=HOST, client="pager")
    try:
        sent = len(lastfm.requests)
        assert similar(pager, id=SEED_ID) == []
        assert len(lastfm.requests) == sent
    finally:
        additions.artist_sync = previous_pages
        pager.close()


def test_radios_and_similar_artists_are_made_a_few_at_a_time_each_kind_apart(
    world: DeliveryWorld, client: SubsonicClient, lastfm: FakeLastFm, radio: Radio
) -> None:
    forget(world, SONG_KEY)
    sent = len(lastfm.requests)
    radio._kinds.update({"one": "songs", "another": "songs"})  # two radios being made
    try:
        assert similar(client, id=SEED_ID) == []  # a third is not begun
        assert len(lastfm.requests) == sent
        # Similar artists made for the pages a client opened do not keep a radio waiting.
        radio._kinds.update({"one": "artists", "another": "artists"})
        assert len(similar(client, id=SEED_ID)) == len(EXPECTED)
    finally:
        for key in ("one", "another"):
            radio._kinds.pop(key, None)


def test_the_playlists_page_says_what_the_key_is_also_used_for(
    world: DeliveryWorld, radio: Radio
) -> None:
    note = "For radio and similar artists in your apps, discovery mixes and agents."
    browser = Browser(world.server.base_url)
    try:
        assert browser.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
        assert note in browser.get("playlists").text
        radio.enabled = False
        try:
            assert note not in browser.get("playlists").text
        finally:
            radio.enabled = True
    finally:
        browser.close()


@pytest.mark.usefixtures("real_key_check")
def test_the_playlists_page_says_when_lastfm_refuses_the_saved_key(
    world: DeliveryWorld, lastfm: FakeLastFm, radio: Radio
) -> None:
    note = "Last.fm refuses this key"
    history = world.services.playlists.history  # type: ignore[union-attr]
    new = {"history_user": "", "history_source": "manual", "history_key": "invented-new-key"}
    form = {**new, "history_key": KEY}  # (the key the other tests go on with)
    browser = Browser(world.server.base_url)
    try:
        assert browser.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
        lastfm.refuse = True
        try:  # saving a key Last.fm refuses is asked about once, and said with the choices
            assert browser.submit("playlists", new, "playlists/connection").status_code == 303
            page = browser.get("playlists").text
            assert note in page and "Last.fm Pro" in page
            choices = "Shijhon's play log, Navidrome's plays or ListenBrainz for listening history"
            assert choices in page.replace("\u2019", "'")
            assert "MusicBrainz for tags" in page
        finally:
            lastfm.refuse = False
            # Restore the shared fixture even if the warning changes.
            assert browser.submit("playlists", form, "playlists/connection").status_code == 303
        assert note not in browser.get("playlists").text
    finally:
        browser.close()
        history.refusals.forget(SecretStr(KEY))


# --- library items ---------------------------------------------------------------------

OWN_KEY = "demo.xx:radio:named:jonahfairbanks:goldenrivers"
PLACED_KEY = f"demo.xx:radio:song:demo:{A_PLACED['ref']['id']}"
OKAFOR_KEY = "demo.xx:radio:artist:umaokafor"
OKAFOR_SIMILAR_KEY = "demo.xx:radio:similar:umaokafor"


def linked_song(world: DeliveryWorld, ref: str) -> str | None:
    """The library song Shijhon links to a catalog song, if any."""

    async def read() -> str | None:
        row = await world.services.store.fetchone(
            "SELECT song_id FROM track_links WHERE track_ref = ?", [f"demo:{ref}"]
        )
        return str(row["song_id"]) if row is not None else None

    return world.server.call(read)


def library_ids(world: DeliveryWorld) -> dict[str, str]:
    """IDs of the library's items: the owned song, the placeholder, and their albums and
    artists."""
    direct = world.nd.client(headers=HOST, client="Radio")
    owned = direct.ok("getSong", {"id": native_song(world)})["song"]
    placed = direct.ok("getSong", {"id": placed_song(world)})["song"]
    return {
        "owned": owned["id"],
        "placed": placed["id"],
        "placed album": placed["albumId"],
        "placed artist": placed["artistId"],
        "owned artist": owned["artistId"],
    }


def navidrome_s(world: DeliveryWorld, ident: str, method: str = "getSimilarSongs2") -> set[str]:
    """Navidrome's own radio of a library item: its artist's songs in the library."""
    direct = world.nd.client(headers=HOST, client="Radio")
    return {s["id"] for s in similar(direct, method, id=ident)}


async def exposed(world: DeliveryWorld, run: str) -> list[tuple[str, int]]:
    """A radio's songs in the exposure log (each once per seed and day), once what waits
    is written."""
    taste = world.services.taste
    assert taste is not None
    await taste.logs.flush()
    rows = await world.services.store.fetchall(
        "SELECT song_id, numbers FROM taste_exposures WHERE source='radio' AND run=?"
        " ORDER BY rowid",
        [run],
    )
    return [(str(row[0]), json.loads(row[1])["position"]) for row in rows]


def test_a_library_song_s_radio_is_what_lastfm_lists_by_its_own_id(
    world: DeliveryWorld, client: SubsonicClient, lastfm: FakeLastFm, radio_log: list[str]
) -> None:
    forget(world, OWN_KEY)
    ids = library_ids(world)
    assert linked_song(world, OWNED_SONG["ref"]["id"]) is None  # owned, linked to nothing
    expected = [{"placed": ids["placed"]}.get(e, e) for e in OWN_EXPECTED]
    asked = len(lastfm.asked("track.getSimilar"))
    for method, _ in METHODS:
        songs = similar(client, method, id=ids["owned"])
        # Last.fm's order, the library's songs as the library's own entries; the song
        # itself (the catalog's recording of it) left out. Navidrome has nothing to add:
        # it is its artist's only song.
        assert [s["id"] for s in songs] == expected
        own = client.ok("getSong", {"id": ids["placed"]})["song"]
        assert next(s for s in songs if s["id"] == ids["placed"]) == own
        assert check("song", songs) == (1, len(expected) - 1)
    # Asked once, by the song's names in the library; saved under them for next time.
    names = [(r["artist"], r["track"]) for r in lastfm.asked("track.getSimilar")[asked:]]
    assert names == [("Jonah Fairbanks", "Golden Rivers")]
    assert saved_at(world, OWN_KEY) is not None
    assert [s["id"] for s in similar(client, id=ids["owned"], count=3)] == expected[:3]
    params = {"id": ids["owned"], "count": 4}
    as_json = client.request("getSimilarSongs2", params, fmt="json").json()["subsonic-response"]
    as_xml = client.request("getSimilarSongs2", params, fmt="xml")
    assert as_xml.headers["content-type"] == "application/xml" and xsd.valid(as_xml.content)
    assert same_data(as_json, ET.fromstring(as_xml.content)) == []  # noqa: S314 - test data
    lines = [line for line in radio_log if line.startswith("getSimilarSongs2 ")]
    assert lines and "a library song;" in lines[0]
    logged = " ".join(radio_log).lower()
    assert not any(name.lower() in logged for name in ("golden", "fairbanks", BAND))
    # The account's exposure log has what the radio showed, each song once however often
    # the radio was asked for that day.
    shown = [song for song, _ in world.server.call(lambda: exposed(world, ids["owned"]))]
    assert set(expected) <= set(shown) and len(shown) == len(set(shown))


def test_navidrome_s_own_radio_fills_up_a_short_one_and_a_linked_song_shares_the_catalog_s(
    world: DeliveryWorld, client: SubsonicClient, lastfm: FakeLastFm, radio_log: list[str]
) -> None:
    forget(world, PLACED_KEY)
    ids = library_ids(world)
    theirs = navidrome_s(world, ids["placed"])
    assert theirs and ids["placed"] not in theirs  # the artist's other songs
    asked = len(lastfm.asked("track.getSimilar"))
    songs = [s["id"] for s in similar(client, id=ids["placed"])]
    # The radio's songs first, in Last.fm's order; Navidrome's own after them, none twice
    # and never the song itself.
    assert songs[: len(PLACED_EXPECTED)] == PLACED_EXPECTED
    assert set(songs[len(PLACED_EXPECTED) :]) <= theirs
    # This soundtrack's last song has a joint credit. Navidrome keeps that one whole.
    joint = linked_song(world, SOUNDTRACK["tracks"][-1]["ref"]["id"])
    assert joint in songs and len(songs) == len(PLACED_EXPECTED) + 4 + 1
    assert len(set(songs)) == len(songs) and ids["placed"] not in songs
    assert any(re.search(r", [1-9][0-9]* of Navidrome.s own", line) for line in radio_log)
    # A placeholder is its catalog song: the catalog item's radio, saved once for both.
    assert saved_at(world, PLACED_KEY) is not None
    assert any("a library song of the catalog's;" in line for line in radio_log)
    by_catalog = [s["id"] for s in similar(client, id=f"sh.tr.demo.{A_PLACED['ref']['id']}")]
    assert by_catalog[: len(PLACED_EXPECTED)] == PLACED_EXPECTED
    assert set(by_catalog[len(PLACED_EXPECTED) :]) <= theirs
    assert len(by_catalog) == len(songs)
    assert len(lastfm.asked("track.getSimilar")) == asked + 1
    # Up to the count: Navidrome's songs only where the radio's do not reach it.
    few = [s["id"] for s in similar(client, id=ids["placed"], count=len(PLACED_EXPECTED) + 2)]
    assert few[: len(PLACED_EXPECTED)] == PLACED_EXPECTED and set(few[-2:]) <= theirs
    assert [s["id"] for s in similar(client, id=ids["placed"], count=4)] == PLACED_EXPECTED[:4]
    # Navidrome's answer with the radio's songs in it, in XML too.
    xml = client.request("getSimilarSongs", {"id": ids["placed"]}, fmt="xml")
    assert xml.headers["content-type"] == "application/xml" and xsd.valid(xml.content)
    shown = [e.get("id") for e in ET.fromstring(xml.content).iter() if e.tag.endswith("song")]  # noqa: S314
    assert shown[: len(PLACED_EXPECTED)] == PLACED_EXPECTED
    assert set(shown[len(PLACED_EXPECTED) :]) <= theirs
    assert len(shown) == len(songs)
    # A cached native fill still honors this caller's current ratings.
    taste = world.services.taste
    assert taste is not None
    try:
        client.ok("setRating", {"id": joint, "rating": "1"})
        world.server.call(taste.logs.flush)
        filtered = [s["id"] for s in similar(client, id=ids["placed"])]
        assert joint not in filtered and len(filtered) == len(PLACED_EXPECTED) + 4
    finally:
        client.ok("setRating", {"id": joint, "rating": "0"})
        world.server.call(taste.logs.flush)


def test_a_library_album_s_and_artist_s_radio(
    world: DeliveryWorld, client: SubsonicClient, lastfm: FakeLastFm, replay: Replay
) -> None:
    forget(world, OKAFOR_KEY, OKAFOR_SIMILAR_KEY)
    ids = library_ids(world)
    band = [f"sh.tr.demo.{row['ref']['id']}" for row in fixture("top-songs-band")["body"]]
    own = [linked_song(world, s["ref"]["id"]) or sid(s) for s in OKAFOR_TOP]
    # The artist's top songs (its placeholders as the library's), and the similar
    # artist's, in turn; the similar artist the catalog does not have, and the one the
    # library has without catalog songs, add none.
    expected = [
        i for pair in zip(own, band[: radio_module.THEIR_SONGS], strict=False) for i in pair
    ]
    expected += own[radio_module.THEIR_SONGS :]
    asked = len(lastfm.asked("artist.getSimilar"))
    songs = [s["id"] for s in similar(client, id=ids["placed artist"])]
    assert songs[: len(expected)] == expected
    assert set(songs[len(expected) :]) == navidrome_s(world, ids["placed artist"]) - set(expected)
    assert [r["artist"] for r in lastfm.asked("artist.getSimilar")[asked:]] == [OKAFOR]
    assert saved_at(world, OKAFOR_KEY) is not None
    # The album's radio is its artist's, and so is the catalog artist's (in the library):
    # the saved list, Last.fm asked nothing more.
    sent = len(lastfm.requests)
    for ident in (ids["placed album"], f"sh.ar.demo.{OKAFOR_ID}"):
        found = [s["id"] for s in similar(client, "getSimilarSongs", id=ident)]
        assert found[: len(expected)] == expected, ident
        assert not any(i.startswith("sh.") for i in found[len(expected) :])
    assert len(lastfm.requests) == sent


def test_navidrome_s_own_radio_stands_in_when_nothing_is_known(
    world: DeliveryWorld, client: SubsonicClient, lastfm: FakeLastFm, radio: Radio
) -> None:
    forget(world, PLACED_KEY, OKAFOR_KEY, OKAFOR_SIMILAR_KEY, OWN_KEY)
    ids = library_ids(world)
    # The owned song by itself: Last.fm lists nothing similar, its artist neither, and
    # Navidrome has nothing.
    del lastfm.tracks[("Jonah Fairbanks", "Golden Rivers")]
    try:
        for fmt in ("json", "xml"):
            ours = client.request("getSimilarSongs2", {"id": ids["owned"]}, fmt=fmt)  # type: ignore[arg-type]
            assert ours.content == empty(world, "getSimilarSongs2", fmt)
    finally:
        lastfm.tracks[("Jonah Fairbanks", "Golden Rivers")] = OWN_SIMILAR
        forget(world, OWN_KEY)
    # Last.fm failing: Navidrome's own radio, as before.
    lastfm.status = 503
    try:
        for ident in (ids["placed"], ids["placed album"], ids["placed artist"]):
            mine = {s["id"] for s in similar(client, id=ident)}
            assert mine and mine == navidrome_s(world, ident), ident
            radio.lastfm_resting_until = 0.0
    finally:
        lastfm.status = 200
    assert saved_at(world, PLACED_KEY) is None


def test_library_items_get_navidrome_s_answer_when_no_radio_can_be_made(
    world: DeliveryWorld, client: SubsonicClient, lastfm: FakeLastFm, radio: Radio
) -> None:
    ids = library_ids(world)
    similar(client, id=ids["placed"])  # (a list saved: it is still not shown below)
    assert saved_at(world, PLACED_KEY) is not None
    theirs = navidrome_s(world, ids["placed"])
    sent = len(lastfm.requests)
    listener = SubsonicClient(
        world.server.base_url, "listener", "invented-listener-password", headers=HOST,
        client="Radio",
    )  # fmt: skip
    try:  # no Last.fm key, ListenBrainz off
        assert {s["id"] for s in similar(listener, id=ids["placed"])} == theirs
    finally:
        listener.close()
    radio.enabled = False
    try:
        assert {s["id"] for s in similar(client, id=ids["placed"])} == theirs
    finally:
        radio.enabled = True
    direct = world.nd.client(headers=HOST, client="Radio")
    zero = {"id": ids["placed"], "count": 0}
    assert client.request("getSimilarSongs2", zero).content == (
        direct.request("getSimilarSongs2", zero).content
    )
    params = {"id": ids["owned"], "f": "jsonp", "callback": "cb"}
    own = direct.request("getSimilarSongs2", params, fmt="xml")
    ours = client.request("getSimilarSongs2", params, fmt="xml")
    assert ours.content == own.content and ours.content.startswith(b"cb(")
    head = client.request("getSimilarSongs2", {"id": ids["placed"]}, http_method="HEAD")
    assert head.status_code == 200 and head.content == b""
    assert len(lastfm.requests) == sent
    # A client walking artist pages: nothing asked for a list not saved.
    forget(world, PLACED_KEY)
    additions = world.services.additions
    assert additions is not None
    pages = Bursts(2, 30.0)
    for page in ("a", "b"):
        pages.note((ADMIN_USER, "pager"), page)
    previous, additions.artist_sync = additions.artist_sync, pages
    pager = world.client(headers=HOST, client="pager")
    try:
        assert {s["id"] for s in similar(pager, id=ids["placed"])} == theirs
    finally:
        additions.artist_sync = previous
        pager.close()
    assert len(lastfm.requests) == sent
    # No release was added, no placeholder written by any of the radios.
    assert world.placeholder_rows() == len(SOUNDTRACK["tracks"])


def test_a_library_song_s_first_radio_waits_within_the_budget_then_answers_what_is_known(
    world: DeliveryWorld, client: SubsonicClient, replay: Replay, radio: Radio
) -> None:
    forget(world, PLACED_KEY)
    ids = library_ids(world)
    theirs = navidrome_s(world, ids["placed"])
    additions = world.services.additions
    assert additions is not None
    budget, additions.budget = additions.budget, 2.0
    # Two at a time: a few of the ten songs within the 1.5 s the list is waited for.
    replay.slow["search"] = 0.6
    try:
        started = time.monotonic()
        first = [s["id"] for s in similar(client, id=ids["placed"])]
        took = time.monotonic() - started
    finally:
        additions.budget = budget
    try:
        known = [i for i in first if i.startswith("sh.")]
        assert took < 3.0 and 0 < len(known) < len(PLACED_EXPECTED)
        # What is known, filled up with Navidrome's own.
        assert first[: len(known)] == PLACED_EXPECTED[: len(known)]
        assert set(first[len(known) :]) <= theirs
        assert len(first) == len(known) + 4 + 1  # four for the seed, one joint credit
        assert saved_at(world, PLACED_KEY) is None  # still being made
        assert until(lambda: saved_at(world, PLACED_KEY) is not None, 20)
    finally:
        replay.slow.clear()
    started = time.monotonic()
    whole = [s["id"] for s in similar(client, id=ids["placed"])]
    assert time.monotonic() - started < 1.0  # the saved list at once
    assert whole[: len(PLACED_EXPECTED)] == PLACED_EXPECTED


def test_a_saved_list_short_of_the_count_answers_at_once_and_is_filled_up_next_time(
    world: DeliveryWorld, client: SubsonicClient, radio: Radio, radio_log: list[str]
) -> None:
    """A saved list one song short of the count, while Navidrome is slow to answer its own
    similar songs (it asks its agents for each similar artist in turn, which can take a
    minute): the request answers with the list's songs within about two seconds, not the
    budget. Navidrome's answer is asked to its end in the background and remembered, so the
    next request is filled up with it at once."""
    ids = library_ids(world)
    similar(client, id=ids["placed"])  # (its list saved)
    assert until(lambda: saved_at(world, PLACED_KEY) is not None, 20)
    theirs = navidrome_s(world, ids["placed"])
    additions = world.services.additions
    assert additions is not None
    upstream = additions.upstream
    send = upstream.send

    async def slow(method: str, raw_path: bytes, *args: Any, **kwargs: Any) -> Any:
        if raw_path.endswith(b"getSimilarSongs2"):
            await anyio.sleep(4)
        return await send(method, raw_path, *args, **kwargs)

    count = len(PLACED_EXPECTED) + 1
    radio._own_kept.clear()
    upstream.send = slow  # type: ignore[method-assign]
    try:
        started = time.monotonic()
        first = [s["id"] for s in similar(client, id=ids["placed"], count=count)]
        took = time.monotonic() - started
        assert took < 3.0 < additions.budget
        assert first == PLACED_EXPECTED
        assert "list saved;" in radio_log[-1] and "own answer not told" in radio_log[-1]
        assert until(lambda: bool(radio._own_kept), 10)  # (came in the background)
        started = time.monotonic()
        filled = [s["id"] for s in similar(client, id=ids["placed"], count=count)]
        assert time.monotonic() - started < 1.0
        assert filled[: len(PLACED_EXPECTED)] == PLACED_EXPECTED and len(filled) == count
        assert set(filled[len(PLACED_EXPECTED) :]) <= theirs
        assert "Navidrome's own answer remembered" in radio_log[-1]
        assert ", 1 of Navidrome's own" in radio_log[-1]
    finally:
        upstream.send = send  # type: ignore[method-assign]
        radio._own_kept.clear()


# --- a library artist's similar artists ------------------------------------------------------


def test_a_library_artist_s_similar_artists_join_navidrome_s_info(
    world: DeliveryWorld,
    client: SubsonicClient,
    lastfm: FakeLastFm,
    radio: Radio,
    radio_log: list[str],
) -> None:
    forget(world, OKAFOR_SIMILAR_KEY)
    ids = library_ids(world)
    artist = ids["placed artist"]
    direct = world.nd.client(headers=HOST, client="Radio")
    lastfm.delay = 3.0
    try:  # The first view: Navidrome's info as it is, not waited for; made in the background.
        for method in ("getArtistInfo2", "getArtistInfo"):
            started = time.monotonic()
            ours = client.request(method, {"id": artist})
            took = time.monotonic() - started
            assert ours.content == direct.request(method, {"id": artist}).content
            assert took < 1.5
        assert any("list made in the background" in line for line in radio_log)
        assert until(lambda: saved_at(world, OKAFOR_SIMILAR_KEY) is not None, 15)
    finally:
        lastfm.delay = 0.0
    found = info(client, "getArtistInfo2", id=artist)
    theirs = info(direct, "getArtistInfo2", id=artist)
    # The catalog's artist as a search shows it, the library's as the library has it, in
    # Last.fm's order; the name the catalog does not have left out.
    assert [a["id"] for a in found["similarArtist"]] == [
        f"sh.ar.demo.{BAND_ID}",
        ids["owned artist"],
    ]
    assert [a["name"] for a in found["similarArtist"]] == [BAND, "Jonah Fairbanks"]
    assert check("artist", found["similarArtist"]) == (1, 1)
    # The rest of the info is Navidrome's.
    rest = {k: v for k, v in found.items() if k != "similarArtist"}
    assert rest == {k: v for k, v in theirs.items() if k != "similarArtist"}
    plain = info(client, "getArtistInfo", id=artist)["similarArtist"]
    assert [a["id"] for a in plain] == [a["id"] for a in found["similarArtist"]]
    assert all(set(a) <= {"id", "name", "coverArt", "artistImageUrl"} for a in plain)
    assert len(info(client, "getArtistInfo2", id=artist, count=1)["similarArtist"]) == 1
    zero = {"id": artist, "count": 0}
    assert client.request("getArtistInfo2", zero).content == (
        direct.request("getArtistInfo2", zero).content
    )
    for method in ("getArtistInfo", "getArtistInfo2"):
        as_json = client.request(method, {"id": artist}, fmt="json").json()["subsonic-response"]
        as_xml = client.request(method, {"id": artist}, fmt="xml")
        assert xsd.valid(as_xml.content)
        assert same_data(as_json, ET.fromstring(as_xml.content)) == []  # noqa: S314 - test data
        assert as_xml.content.count(b"<similarArtist ") == 2
    # As before: an account without a Last.fm key, the setting off.
    listener = SubsonicClient(
        world.server.base_url, "listener", "invented-listener-password", headers=HOST,
        client="Radio",
    )  # fmt: skip
    try:
        assert listener.request("getArtistInfo2", {"id": artist}).content == (
            direct.request("getArtistInfo2", {"id": artist}).content
        )
    finally:
        listener.close()
    radio.enabled = False
    try:
        assert client.request("getArtistInfo2", {"id": artist}).content == (
            direct.request("getArtistInfo2", {"id": artist}).content
        )
    finally:
        radio.enabled = True


def test_a_library_artist_s_info_asks_nothing_while_a_client_walks_artist_pages(
    world: DeliveryWorld, lastfm: FakeLastFm, replay: Replay
) -> None:
    forget(world, OKAFOR_SIMILAR_KEY)
    ids = library_ids(world)
    additions = world.services.additions
    assert additions is not None
    pages = Bursts(2, 30.0)
    for page in ("a", "b"):
        pages.note((ADMIN_USER, "pager"), page)
    previous, additions.artist_sync = additions.artist_sync, pages
    pager = world.client(headers=HOST, client="pager")
    direct = world.nd.client(headers=HOST, client="Radio")
    sent, before = len(lastfm.requests), replay.api_requests
    try:
        ours = pager.request("getArtistInfo2", {"id": ids["placed artist"]})
        assert (
            ours.content == direct.request("getArtistInfo2", {"id": ids["placed artist"]}).content
        )
        time.sleep(0.5)  # (a list made behind the answer would have asked by now)
    finally:
        additions.artist_sync = previous
        pager.close()
    assert len(lastfm.requests) == sent and replay.api_requests == before
    assert saved_at(world, OKAFOR_SIMILAR_KEY) is None


# --- songs only the library has, compilations, and artist info by other IDs --------------

DISTANT_KEY = f"demo.xx:radio:song:demo:{BAND_SONGS['Distant']['ref']['id']}"
COMPILATION_KEY = "demo.xx:radio:artists:umaokafor:mirakessel:silasprescott"


def only_ours(world: DeliveryWorld) -> str:
    found = world.nd.client().ok("search3", {"query": "Low Ceiling", "artistCount": 0})
    return str(next(s for s in found["searchResult3"]["song"] if s["artist"] == KESSEL)["id"])


def test_a_song_only_the_library_has_keeps_its_place(
    world: DeliveryWorld, client: SubsonicClient
) -> None:
    """The catalog does not have the song listed first; the library does: it is first."""
    forget(world, DISTANT_KEY)
    seed = sid(BAND_SONGS["Distant"])
    first = [s["id"] for s in similar(client, id=seed, count=2)]
    assert first == [only_ours(world), sid(BAND_SONGS["Burning Engines"])]
    assert similar(client, id=seed, count=1)[0] == client.ok("getSong", {"id": first[0]})["song"]
    # The saved list holds the library's song by its ID: no search to show it again.
    assert only_ours(world) in saved_refs(world, DISTANT_KEY)


def test_a_compilation_s_radio_is_its_performers(
    world: DeliveryWorld, client: SubsonicClient, lastfm: FakeLastFm
) -> None:
    forget(world, COMPILATION_KEY, OKAFOR_SIMILAR_KEY)
    direct = world.nd.client(headers=HOST, client="Radio")
    albums = direct.ok("search3", {"query": "Summer Mix", "songCount": 0, "artistCount": 0})
    album = next(a for a in albums["searchResult3"]["album"] if a["name"] == "Summer Mix")
    asked = len(lastfm.asked("artist.getSimilar"))
    songs = [s["id"] for s in similar(client, id=album["id"])]
    okafor = [linked_song(world, s["ref"]["id"]) or sid(s) for s in OKAFOR_TOP]
    band = [f"sh.tr.demo.{row['ref']['id']}" for row in fixture("top-songs-band")["body"]]
    # Its performers' top songs, then those of the artists similar to them, a few of each.
    assert songs[0] == okafor[0] and set(okafor[: radio_module.THEIR_SONGS]) <= set(songs)
    assert set(band[: radio_module.THEIR_SONGS]) <= set(songs)
    performers = [r["artist"] for r in lastfm.asked("artist.getSimilar")[asked:]]
    assert performers == [OKAFOR, KESSEL, "Silas Prescott"]
    assert saved_at(world, COMPILATION_KEY) is not None


def test_a_linked_song_s_cold_radio_asks_the_catalog_nothing_during_a_sync(
    world: DeliveryWorld, replay: Replay, lastfm: FakeLastFm
) -> None:
    forget(world, PLACED_KEY)
    ids = library_ids(world)
    additions = world.services.additions
    assert additions is not None
    pages = Bursts(2, 30.0)
    for page in ("a", "b"):
        pages.note((ADMIN_USER, "pager"), page)
    previous, additions.artist_sync = additions.artist_sync, pages
    pager = world.client(headers=HOST, client="pager")
    before, sent = replay.api_requests, len(lastfm.requests)
    try:
        for ident in (ids["placed"], f"sh.tr.demo.{A_PLACED['ref']['id']}"):
            assert {s["id"] for s in similar(pager, id=ident)} == navidrome_s(world, ids["placed"])
    finally:
        additions.artist_sync = previous
        pager.close()
    assert replay.api_requests == before and len(lastfm.requests) == sent


def test_a_library_artist_s_info_by_its_catalog_id_an_album_s_or_a_song_s(
    world: DeliveryWorld, client: SubsonicClient
) -> None:
    ids = library_ids(world)
    artist = ids["placed artist"]
    forget(world, OKAFOR_SIMILAR_KEY)
    info(client, "getArtistInfo2", id=artist)
    assert until(lambda: saved_at(world, OKAFOR_SIMILAR_KEY) is not None, 15)
    direct = world.nd.client(headers=HOST, client="Radio")
    listed = [a["id"] for a in info(client, "getArtistInfo2", id=artist)["similarArtist"]]
    assert listed == [f"sh.ar.demo.{BAND_ID}", ids["owned artist"]]
    # The catalog's ID of an artist the library has: Navidrome's info of that artist.
    alias = info(client, "getArtistInfo2", id=f"sh.ar.demo.{OKAFOR_ID}")
    theirs = info(direct, "getArtistInfo2", id=artist)
    assert [a["id"] for a in alias["similarArtist"]] == listed
    assert {k: v for k, v in alias.items() if k != "similarArtist"} == {
        k: v for k, v in theirs.items() if k != "similarArtist"
    }
    # An album's or a song's ID: Navidrome's info of its artist, with the same list.
    for ident in (ids["placed album"], ids["placed"]):
        for method in ("getArtistInfo", "getArtistInfo2"):
            own = direct.request(method, {"id": ident}).json()["subsonic-response"]
            ours = client.request(method, {"id": ident}).json()["subsonic-response"]
            if own["status"] != "ok":  # (Navidrome takes an artist's ID alone here)
                assert ours == own, (method, ident)
                continue
            element = "artistInfo2" if method == "getArtistInfo2" else "artistInfo"
            assert [a["id"] for a in ours[element]["similarArtist"]] == listed, (method, ident)


# --- songs not shown, mapped IDs, uncertain checks, local tags, curated compilations --------


def replace_first_saved(world: DeliveryWorld, key: str, ident: str) -> None:
    """The saved list's first song as a library song of this ID (one that is gone)."""

    async def change() -> None:
        store = world.services.store
        row = await store.fetchone("SELECT releases FROM discographies WHERE key = ?", [key])
        assert row is not None
        songs = json.loads(row["releases"])
        assert songs[0]["ref"]["catalog"] == radio_module.LIBRARY_SONG
        songs[0]["ref"]["id"] = ident
        await store.execute(
            "UPDATE discographies SET releases = ? WHERE key = ?", [json.dumps(songs), key]
        )

    world.server.call(change)


def test_a_saved_song_the_caller_is_not_given_takes_no_place(
    world: DeliveryWorld, client: SubsonicClient
) -> None:
    forget(world, DISTANT_KEY)
    seed = sid(BAND_SONGS["Distant"])
    similar(client, id=seed)
    replace_first_saved(world, DISTANT_KEY, "nosuchsong00000000000")
    assert [s["id"] for s in similar(client, id=seed, count=1)] == [
        sid(BAND_SONGS["Burning Engines"])
    ]


def test_artist_info_by_the_catalog_ids_of_an_album_and_a_song_the_library_has(
    world: DeliveryWorld, client: SubsonicClient
) -> None:
    ids = library_ids(world)
    if saved_at(world, OKAFOR_SIMILAR_KEY) is None:
        info(client, "getArtistInfo2", id=ids["placed artist"])
        assert until(lambda: saved_at(world, OKAFOR_SIMILAR_KEY) is not None, 15)
    listed = [f"sh.ar.demo.{BAND_ID}", ids["owned artist"]]
    for ident in (
        f"sh.al.demo.{item('album-soundtrack-expanded')}",
        f"sh.tr.demo.{A_PLACED['ref']['id']}",
    ):
        for method in ("getArtistInfo", "getArtistInfo2"):
            element = "artistInfo2" if method == "getArtistInfo2" else "artistInfo"
            assert [a["id"] for a in info(client, method, id=ident)["similarArtist"]] == listed
            as_xml = client.request(method, {"id": ident}, fmt="xml")
            assert b'status="ok"' in as_xml.content and xsd.valid(as_xml.content), (method, ident)
            assert as_xml.content.count(b"<similarArtist ") == 2, (method, ident, element)


def test_an_uncertain_check_of_a_mapped_song_leaves_the_request_as_before(
    world: DeliveryWorld, client: SubsonicClient, radio: Radio
) -> None:
    ids = library_ids(world)

    async def unsure(*args: Any, **kwargs: Any) -> Any:
        raise radio_module._NotTold

    radio._native_item = unsure  # type: ignore[method-assign]
    try:
        mapped = {s["id"] for s in similar(client, id=f"sh.tr.demo.{A_PLACED['ref']['id']}")}
    finally:
        del radio._native_item
    assert mapped == navidrome_s(world, ids["placed"])  # Navidrome's own radio, as before


def test_a_list_made_from_a_linked_song_s_tags_is_saved_under_its_names(
    world: DeliveryWorld, client: SubsonicClient, replay: Replay
) -> None:
    named = f"demo.xx:radio:named:{fold(OKAFOR)}:{fold(A_PLACED['title'])}"
    forget(world, PLACED_KEY, named)
    ids = library_ids(world)
    replay.failing[f"songs/{A_PLACED['ref']['id']}"] = 404  # the catalog song not told now
    try:
        songs = [s["id"] for s in similar(client, id=ids["placed"])]
    finally:
        replay.failing.clear()
    assert songs[: len(PLACED_EXPECTED)] == PLACED_EXPECTED  # made from its tags
    assert saved_at(world, PLACED_KEY) is None and saved_at(world, named) is not None
    # Shown again at once, while the catalog item's own list is made.
    assert [s["id"] for s in similar(client, id=ids["placed"])][:2] == PLACED_EXPECTED[:2]
    assert until(lambda: saved_at(world, PLACED_KEY) is not None, 15)


def test_a_compilation_credited_to_a_curator_is_its_performers(
    world: DeliveryWorld, client: SubsonicClient
) -> None:
    direct = world.nd.client(headers=HOST, client="Radio")
    found = direct.ok("search3", {"query": "Marlow", "songCount": 0, "artistCount": 0})
    albums = {a["name"]: a for a in found["searchResult3"]["album"]}
    curated, single = albums["Marlow Selects"], albums["Marlow After Hours"]
    assert curated["artist"] == "DJ Marlow" and curated.get("isCompilation") is True
    performers = "demo.xx:radio:artists:umaokafor:mirakessel"
    forget(world, performers, OKAFOR_KEY, "demo.xx:radio:artist:djmarlow")
    assert similar(client, id=curated["id"])
    assert saved_at(world, performers) is not None
    # One performer: that performer's own radio.
    assert similar(client, id=single["id"])
    assert saved_at(world, OKAFOR_KEY) is not None
    assert saved_at(world, "demo.xx:radio:artist:djmarlow") is None


def test_during_a_sync_a_saved_album_radio_answers_and_nothing_else_is_asked(
    world: DeliveryWorld, client: SubsonicClient, replay: Replay, lastfm: FakeLastFm
) -> None:
    """The album's lookup that finds its list may run (cached, as before): a saved list
    answers. A list that is not saved is not made, and the catalog's identity is not
    checked for it."""
    album = f"sh.al.demo.{item('album-anniversary-standard')}"
    forget(world, BAND_KEY, SONG_KEY)
    saved = [s["id"] for s in similar(client, id=album)]
    assert saved and saved_at(world, BAND_KEY) is not None
    cache = world.services.catalog
    assert cache is not None
    cache.album.cache_clear()  # type: ignore[attr-defined]
    checks: list[int] = []
    guard = cache.validate_identity  # type: ignore[attr-defined]

    async def counted() -> None:
        checks.append(1)
        await guard()

    additions = world.services.additions
    assert additions is not None
    pages = Bursts(2, 30.0)
    for page in ("a", "b"):
        pages.note((ADMIN_USER, "pager"), page)
    previous, additions.artist_sync = additions.artist_sync, pages
    pager = world.client(headers=HOST, client="pager")
    before, sent = replay.api_requests, len(lastfm.requests)
    try:
        assert [s["id"] for s in similar(pager, id=album)] == saved  # the saved list
        cache.validate_identity = counted  # type: ignore[attr-defined]
        assert similar(pager, id=SEED_ID) == []  # (no list saved: nothing to check either)
    finally:
        additions.artist_sync = previous
        pager.close()
        if "validate_identity" in vars(cache):
            del cache.validate_identity  # type: ignore[attr-defined]
    assert checks == [] and len(lastfm.requests) == sent
    assert [r for r in replay.log[before:] if not r.startswith("albums/")] == []


# --- the first answer, with a slow catalog ----------------------------------------------------

SLOW_SEARCH = 1.5  # seconds a catalog search takes (a busy add-on's)
AT_ONCE = 10  # what the catalog lets go at once (an add-on's request burst, by default)
LONG_SEED = BAND_SONGS["Restless Pilots"]
LONG_KEY = f"demo.xx:radio:song:demo:{LONG_SEED['ref']['id']}"
# Fifty songs Last.fm lists as similar to it: those of catalog artists first (a search
# each), then those of artists the library has (the placeholders' at once).
LONG_SIMILAR = [
    (BAND, "Distant"),
    (BAND, "Frozen Rivers"),
    (BAND, "Frozen Shadows"),
    (BAND, "Open 3"),
    *PEERS,
    ("Jonah Fairbanks", "Golden Rivers"),
    (OKAFOR, A_PLACED["title"]),
]
SEARCHES = {
    BAND: "search-anniversary",
    "Silas Prescott": "search-covers",
    "Jonah Fairbanks": "search-ep",
    OKAFOR: "search-soundtrack",
}


def test_song_radio_keeps_the_first_four_and_two_each_after_hides(
    world: DeliveryWorld,
    client: SubsonicClient,
    replay: Replay,
    lastfm: FakeLastFm,
    radio: Radio,
) -> None:
    band = ["Distant", "Frozen Rivers", "Frozen Shadows", "Open 3", "Iron Parade", "Copper 2"]
    guests = ["Glass Stones", "Golden Tides", "Pale Lanterns", "Amber Canyon"]
    listed = [(BAND, title) for title in band] + [("Silas Prescott", title) for title in guests]
    for artist, title in listed:
        replay.aliases[f"{artist} {title}".lower()] = TERMS[SEARCHES[artist]]
    lastfm.tracks[(BAND, LONG_SEED["title"])] = [*listed, *PEERS[:4]]
    forget(world, LONG_KEY)
    taste = world.services.taste
    assert taste is not None
    users = world.nd.native("GET", "user").json()
    owner = next(u["id"] for u in users if u["userName"] == ADMIN_USER)
    change = None
    seed = sid(LONG_SEED)
    tail = [*guests[:2], *(title for _, title in PEERS[:4])]
    try:
        assert [s["title"] for s in similar(client, id=seed)] == [*band[:4], *tail]
        assert len(saved_refs(world, LONG_KEY)) == len(listed) + 4  # replacements remain
        clear_cache(world)
        sent = replay.api_requests
        change = world.server.call(
            lambda: taste.steering.steer(
                owner, "hide", "song", sid(BAND_SONGS[band[0]]), source="dashboard"
            )
        )
        assert [s["title"] for s in similar(client, id=seed)] == [*band[1:5], *tail]
        radio.varied = True
        shown = similar(client, id=seed)
        assert len(shown) == 10 and band[0] not in {s["title"] for s in shown}
        assert sum(s["artist"] == BAND for s in shown) == 4
        assert sum(s["artist"] == "Silas Prescott" for s in shown) == 2
        assert replay.api_requests == sent  # the saved list knows the seed's artist
    finally:
        radio.varied = False
        if change is not None:
            world.server.call(lambda: taste.steering.undo(owner, change.id, source="dashboard"))
        del lastfm.tracks[(BAND, LONG_SEED["title"])]
        forget(world, LONG_KEY)


class Searches(list[tuple[float, int | None]]):
    """Each catalog search's (time, urgency), and its term (``terms``)."""

    def __init__(self) -> None:
        super().__init__()
        self.terms: list[str] = []


@pytest.fixture
def slow_catalog(
    world: DeliveryWorld, replay: Replay, lastfm: FakeLastFm, radio: Radio
) -> Iterator[Searches]:
    """A catalog whose searches take ``SLOW_SEARCH`` and that lets ``AT_ONCE`` requests go
    at once; Last.fm lists ``LONG_SIMILAR``. Yields each search's (time, urgency), and its
    term."""
    for artist, title in LONG_SIMILAR:
        if artist in SEARCHES:
            replay.aliases[f"{artist} {title}".lower()] = TERMS[SEARCHES[artist]]
    lastfm.tracks[(BAND, LONG_SEED["title"])] = LONG_SIMILAR
    cache = world.services.catalog
    assert cache is not None
    inner: Any = cache.inner  # type: ignore[attr-defined]
    searches = Searches()
    asked = inner.asked

    async def noted(key: str, entry: str) -> None:
        if key == "search":
            urgency = pacing.current()
            searches.append((time.monotonic(), urgency.level if urgency else None))
            searches.terms.append(entry.removeprefix("search?term="))
        await asked(key, entry)

    async def at_once() -> int:
        return AT_ONCE

    inner.asked, inner.requests_at_once = noted, at_once
    replay.slow["search"] = SLOW_SEARCH
    forget(world, LONG_KEY)
    try:
        yield searches
    finally:
        replay.slow.clear()
        del inner.asked, inner.requests_at_once
        del lastfm.tracks[(BAND, LONG_SEED["title"])]


def timed(client: SubsonicClient, ident: str, **params: Any) -> tuple[list[str], float]:
    started = time.monotonic()
    songs = [s["id"] for s in similar(client, id=ident, **params)]
    return songs, time.monotonic() - started


def test_a_slow_catalog_s_first_answer_holds_the_count_or_a_first_page_at_once(
    world: DeliveryWorld, client: SubsonicClient, slow_catalog: list[tuple[float, int | None]]
) -> None:
    """Ten searches at once: the first five songs are there after one search's time, and
    a first page of a count of fifty soon after; the list is completed in the background
    as background work at the catalog, and the next request has it at once."""
    five, took_five = timed(client, sid(LONG_SEED), count=5)
    answered = time.monotonic()  # (the searches after it are the list's background part)
    print(f"radio timing: count 5 first answer {took_five:.2f}s, {len(five)} songs")
    assert len(five) == 5 and took_five < 2 * SLOW_SEARCH + 0.5
    assert until(lambda: saved_at(world, LONG_KEY) is not None, 30)
    # Before the answer the searches went at once, as the catalog lets them; after it they
    # are background work (after the listeners' requests).
    before = [level for at, level in slow_catalog if at < answered - SLOW_SEARCH / 2]
    after = [level for at, level in slow_catalog if at > answered + SLOW_SEARCH / 2]
    assert len(before) == AT_ONCE // 2 and pacing.WARM not in before  # (half the burst)
    assert len(after) > AT_ONCE and set(after) == {pacing.WARM}
    whole, took_saved = timed(client, sid(LONG_SEED), count=50)
    print(f"radio timing: saved list {took_saved:.2f}s, {len(whole)} songs")
    assert took_saved < 1.0 and len(whole) >= 40
    assert five == whole[:5]
    # A count of fifty: a first page, in the list's order.
    forget(world, LONG_KEY)
    page, took_page = timed(client, sid(LONG_SEED), count=50)
    print(f"radio timing: count 50 first answer {took_page:.2f}s, {len(page)} songs")
    # (Half the burst at once: two rounds for ten songs, a third when a clean or explicit
    # twin of the first ten is shown as one.)
    assert took_page < 3 * SLOW_SEARCH + 0.5
    assert radio_module.FIRST_PAGE <= len(page) < len(whole)
    assert page == whole[: len(page)]
    assert until(lambda: saved_at(world, LONG_KEY) is not None, 30)


def test_a_library_song_s_linked_similar_songs_answer_without_waiting_for_the_catalog(
    world: DeliveryWorld,
    client: SubsonicClient,
    lastfm: FakeLastFm,
    slow_catalog: Searches,
) -> None:
    """The songs the library has are looked up there first: one Shijhon links to a catalog
    song (a placeholder here) is that recording, with no catalog search - a library song
    whose similar songs are placeholders answers within a catalog search's time, and the
    list keeps the catalog's songs. An owned song Shijhon does not link is the catalog's
    recording only after the catalog's search (its length and ISRC say which it is)."""
    placed = [(OKAFOR, t) for t in list(OKAFOR_SONGS)[:3]]
    lastfm.tracks[(KESSEL, "Low Ceiling")] = [
        *placed,
        ("Jonah Fairbanks", "Golden Rivers"),
        *LONG_SIMILAR[:20],
    ]
    named = f"demo.xx:radio:named:{fold(KESSEL)}:{fold('Low Ceiling')}"
    listed = {f"{a} {t}".lower() for a, t in lastfm.tracks[(KESSEL, "Low Ceiling")]}
    forget(world, named)
    searched = len(slow_catalog)
    try:
        songs, took = timed(client, only_ours(world), count=2)
        assert until(lambda: saved_at(world, named) is not None, 30)
    finally:
        del lastfm.tracks[(KESSEL, "Low Ceiling")]
    print(f"radio timing: library song, linked similar songs {took:.2f}s")
    assert took < SLOW_SEARCH and len(songs) == 2
    assert all(not s.startswith("sh.") for s in songs)  # the library's own entries
    refs = saved_refs(world, named)
    assert refs[:3] == [OKAFOR_SONGS[t]["ref"]["id"] for _, t in placed]  # the catalog's
    assert OWNED_SONG["ref"]["id"] == refs[3]  # (found by the catalog's search)
    # No search for the placeholders. (Only the radio's own searches count: Shijhon's
    # other background work, such as the placeholders' credit repair two minutes after a
    # start, may search the catalog meanwhile.)
    assert sum(1 for term in slow_catalog.terms[searched:] if term in listed) <= 21
    whole = [s["id"] for s in similar(client, id=only_ours(world), count=4)]
    assert whole[2] == library_ids(world)["owned"]  # third song by the same artist skipped


def test_another_recording_under_the_same_title_is_never_the_catalog_s_song(
    world: DeliveryWorld, client: SubsonicClient
) -> None:
    """The library's live take of "Glass Stones" (another length and ISRC) is not the
    catalog's recording a source lists: the radio has the catalog's song, saved as such."""
    forget(world, SONG_KEY)
    songs = [s["id"] for s in similar(client, id=SEED_ID)]
    assert sid(PRESCOTT["Glass Stones"]) in songs
    assert PRESCOTT["Glass Stones"]["ref"]["id"] in saved_refs(world, SONG_KEY)


@pytest.mark.parametrize("search_seconds", [SLOW_SEARCH, 0.0])
def test_a_radio_never_delays_a_listener_s_play_or_search(
    world: DeliveryWorld,
    client: SubsonicClient,
    lastfm: FakeLastFm,
    replay: Replay,
    slow_catalog: list[tuple[float, int | None]],
    search_seconds: float,
) -> None:
    """At the add-on's own limit (the real pacer, its default 5 a second and 10 at once,
    for every catalog request): radios made at once never delay a listener. Their
    requests go after a listener's, take turns only while half the burst is left, and are
    at most half the burst at once, seed lookups too - so a play's and a search's turns, a
    listener's song lookup, and a listener's search that one of the radios is already
    making (it joins it) all come at once, slow searches or quick ones."""
    cache = world.services.catalog
    assert cache is not None
    inner: Any = cache.inner  # type: ignore[attr-defined]
    noted, at_once = inner.asked, inner.requests_at_once
    pace = pacing.AddonPace(pacing.Limits(5.0, 10, 0))
    replay.slow["search"] = search_seconds
    in_flight = [0, 0]  # the radios' catalog requests under way: now, and the most at once
    radio_turns = [0]

    async def paced(key: str, entry: str) -> None:
        urgency = pacing.current()
        radio = urgency is not None and urgency.yields
        with pacing.urgent(urgency or pacing.Urgency(pacing.QUEUED)):  # (as an add-on's)
            await pace.request()
        radio_turns[0] += radio
        in_flight[0] += radio
        in_flight[1] = max(in_flight)
        try:
            await noted(key, entry)
        finally:
            in_flight[0] -= radio

    async def burst() -> int:
        return pace.burst

    async def turns() -> tuple[float, float]:
        """A play's turn and a listener's search's, as asked now."""
        waits = []
        for level in (pacing.PLAY, pacing.QUEUED):
            with pacing.urgent(level):
                started = time.monotonic()
                await pace.request()
                waits.append(time.monotonic() - started)
        return waits[0], waits[1]

    # A search one of the radios makes (its 30th song), as a listener asks for it.
    artist, title = LONG_SIMILAR[30]
    shared_term = additions_module._term(f"{artist} {title}")

    async def shared_search() -> float:
        started = time.monotonic()
        with pacing.urgent(pacing.QUEUED):
            await cache.search(shared_term, additions_module.SEARCH_LIMIT)
        return time.monotonic() - started

    # (Two: as many radios as are made at once, ``BUILDS``.)
    seeds = {LONG_KEY: sid(LONG_SEED), SONG_KEY: SEED_ID}
    forget(world, SONG_KEY)
    inner.asked, inner.requests_at_once = paced, burst
    waits: list[tuple[float, float]] = []
    lookups: list[float] = []
    shared: list[float] = []
    try:
        with ThreadPoolExecutor(len(seeds)) as pool:
            answers = [pool.submit(timed, client, seed, count=5) for seed in seeds.values()]
            # (A play and a search each second: a busy listener, two of the five a second.)
            while not all(saved_at(world, key) for key in seeds) and len(waits) < 90:
                waits.append(world.server.call(turns))
                started = time.monotonic()
                client.ok("getSong", {"id": SEED_ID})  # (a song with a lookup of its own)
                lookups.append(time.monotonic() - started)
                if len(waits) == 2:
                    shared.append(world.server.call(shared_search))
                time.sleep(1.0)
            for answer in answers:
                assert len(answer.result(30)[0]) >= 1
        assert all(saved_at(world, key) for key in seeds)
        assert radio_turns[0] >= 20 and len(waits) >= 3  # (asked all through the making)
        assert max(max(w) for w in waits) < 0.02, max(max(w) for w in waits)
        assert max(lookups) < 0.5, max(lookups)  # (a whole request, at once at the add-on)
        assert shared and shared[0] < search_seconds + 0.5, shared  # (never the radio's turn)
        assert in_flight[1] <= pace.burst // 2  # (half the burst at once at most)
    finally:
        inner.asked, inner.requests_at_once = noted, at_once


# --- varied picks ---------------------------------------------------------------------------


@pytest.fixture
def long_list(
    world: DeliveryWorld, replay: Replay, lastfm: FakeLastFm, radio: Radio
) -> Iterator[list[str]]:
    """``LONG_SIMILAR``'s radio saved, and its songs as a request is shown them in the
    list's order; varied picks on for the test."""
    for artist, title in LONG_SIMILAR:
        if artist in SEARCHES:
            replay.aliases[f"{artist} {title}".lower()] = TERMS[SEARCHES[artist]]
    lastfm.tracks[(BAND, LONG_SEED["title"])] = LONG_SIMILAR
    forget(world, LONG_KEY)
    c = world.client(headers=HOST, client="Radio")
    try:
        similar(c, id=sid(LONG_SEED), count=50)
        assert until(lambda: saved_at(world, LONG_KEY) is not None, 30)
        ordered = [s["id"] for s in similar(c, id=sid(LONG_SEED), count=50)]
        radio.varied = True
        yield ordered
    finally:
        radio.varied = False
        c.close()
        del lastfm.tracks[(BAND, LONG_SEED["title"])]


def hide_saved(world: DeliveryWorld, key: str, at: int) -> None:
    """The saved list's song at ``at`` as a library song nobody is given (one that is gone)."""

    async def change() -> None:
        store = world.services.store
        row = await store.fetchone("SELECT releases FROM discographies WHERE key = ?", [key])
        assert row is not None
        songs = json.loads(row["releases"])
        songs[at]["ref"] = {"catalog": radio_module.LIBRARY_SONG, "id": "nosuchsong0000000000"}
        songs[at]["isrc"] = None
        await store.execute(
            "UPDATE discographies SET releases = ? WHERE key = ?", [json.dumps(songs), key]
        )

    world.server.call(change)


def test_a_few_songs_of_a_saved_radio_are_picked_at_random_from_its_top(
    world: DeliveryWorld, client: SubsonicClient, long_list: list[str]
) -> None:
    """An app asking for five songs at a time gets other songs each time, all of them from
    the radio's top (its first 20 here), none twice, never one it is not given - which
    makes room for another. One asking for the whole list gets the same songs."""
    top = radio_module.VARIED_TOP
    hidden = long_list[2]
    hide_saved(world, LONG_KEY, 2)  # (the third song of the saved list: shown to nobody)
    picks = [[s["id"] for s in similar(client, id=sid(LONG_SEED), count=5)] for _ in range(8)]
    allowed = set(long_list[: top + 1]) - {hidden}  # (the top, the hidden song's room given)
    for pick in picks:
        assert len(pick) == len(set(pick)) == 5 and set(pick) <= allowed, pick
    assert len({frozenset(pick) for pick in picks}) > 1  # not the same five each time
    assert len({tuple(pick) for pick in picks}) > 1
    # Twice the count when that is more than the top: a count of 15 picks from the first 30.
    fifteen = [s["id"] for s in similar(client, id=sid(LONG_SEED), count=15)]
    assert len(set(fifteen)) == 15 and set(fifteen) <= set(long_list[: 2 * 15 + 1])
    # The whole list: the same songs, in an order that may vary.
    whole = [s["id"] for s in similar(client, id=sid(LONG_SEED), count=50)]
    assert sorted(whole) == sorted(s for s in long_list if s != hidden)


def test_without_varied_picks_a_radio_s_first_songs_come_in_order(
    world: DeliveryWorld, client: SubsonicClient, radio: Radio, long_list: list[str]
) -> None:
    radio.varied = False
    for _ in range(3):
        assert [s["id"] for s in similar(client, id=sid(LONG_SEED), count=5)] == long_list[:5]
    assert [s["id"] for s in similar(client, id=sid(LONG_SEED), count=50)] == long_list


# --- the delta review's cases -----------------------------------------------------------------


def test_a_song_known_while_the_caller_s_songs_are_told_is_shown(
    world: DeliveryWorld,
    client: SubsonicClient,
    replay: Replay,
    radio: Radio,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first answer's first song is one the caller is not shown, and while that is
    told the list is completed: what became known then is told too - never no songs."""
    forget(world, SONG_KEY)
    replay.slow["search"] = 0.3
    entries = radio._entries
    calls: list[int] = []

    async def first_hidden(call: Any, songs: Any, count: int, *rest: Any) -> Any:
        calls.append(len(songs))
        if len(calls) == 1:  # (nothing shown of the first songs: told slowly)
            making = next(iter(radio._making.values()), None)
            if making is not None:
                await making.done.wait()
            return [], 0
        return await entries(call, songs, count, *rest)

    monkeypatch.setattr(radio, "_entries", first_hidden)
    try:
        songs = [s["id"] for s in similar(client, id=SEED_ID, count=1)]
    finally:
        replay.slow.clear()
    assert len(calls) >= 2 and calls[-1] > calls[0]  # (told again, with more songs)
    assert songs == [sid(BAND_SONGS["Burning Engines"])]


def age(world: DeliveryWorld, *keys: str) -> None:
    """The saved lists as made long ago (past every age)."""

    async def change() -> None:
        for key in keys:
            await world.services.store.execute(
                "UPDATE discographies SET fetched_at = 0 WHERE key = ?", [key]
            )

    world.server.call(change)


def test_an_artist_s_radio_made_again_asks_for_its_similar_artists_again(
    world: DeliveryWorld, client: SubsonicClient, replay: Replay, lastfm: FakeLastFm
) -> None:
    """A radio past its age is made again with what is similar now: its similar artists,
    past their age too, are asked for again (once), not taken from the old list."""
    forget(world, BAND_KEY, BAND_SIMILAR_KEY)
    similar(client, id=f"sh.ar.demo.{BAND_ID}")
    assert until(lambda: saved_at(world, BAND_SIMILAR_KEY) is not None, 10)
    before = lastfm.artists[BAND]
    lastfm.artists[BAND] = ["Silas Prescott", OKAFOR]  # (what is similar now)
    replay.aliases["silas prescott"] = TERMS["search-covers"]
    age(world, BAND_KEY, BAND_SIMILAR_KEY)
    asked = len(lastfm.asked("artist.getSimilar"))
    try:
        similar(client, id=f"sh.ar.demo.{BAND_ID}")  # (the old list, made again behind it)
        assert until(lambda: (saved_at(world, BAND_KEY) or 0) > 0, 15)
        assert until(lambda: (saved_at(world, BAND_SIMILAR_KEY) or 0) > 0, 15)
    finally:
        lastfm.artists[BAND] = before
    assert len(lastfm.asked("artist.getSimilar")) == asked + 1  # (once)

    async def names() -> list[str]:
        store = world.services.additions.discographies  # type: ignore[union-attr]
        saved = await store.get_artists(BAND_SIMILAR_KEY)
        assert saved is not None and saved.fresh
        return [name for name, _ in saved.artists]

    assert "Silas Prescott" in world.server.call(names)


# --- the real-app check of 2026-11-29 -----------------------------------------------------------


def test_a_song_listenbrainz_does_not_know_answers_in_time_with_its_artist_s_songs(
    world: DeliveryWorld, replay: Replay, listenbrainz: FakeListenBrainz, radio: Radio
) -> None:
    """For someone without Last.fm (ListenBrainz the only source, one request a second), a
    song ListenBrainz knows nothing similar to is filled up with its artist's radio, whose
    similar artists are not saved yet: that takes longer than the wait. The first answer
    does not wait for it: the artist's own top songs (asked at once) as soon as ListenBrainz
    has said it knows nothing similar."""
    seed = BAND_SONGS["Wild Cities"]
    key = f"demo.xx:radio:song:demo:{seed['ref']['id']}"
    band_top = fixture("top-songs-band")["body"]
    # Fifteen similar artists, as ListenBrainz lists them: most of them a catalog search each.
    others = [f"Invented Peer {n}" for n in range(13)]
    listenbrainz.artist(
        BAND, [t["title"] for t in band_top[:5]], [OKAFOR, "Silas Prescott", *others]
    )
    replay.aliases["silas prescott"] = TERMS["search-covers"]
    forget(world, key, BAND_KEY, BAND_SIMILAR_KEY)
    additions = world.services.additions
    assert additions is not None
    budget, additions.budget = additions.budget, 6.0
    replay.slow["search"] = 0.5
    listener = SubsonicClient(
        world.server.base_url, "listener", "invented-listener-password", headers=HOST,
        client="Radio",
    )  # fmt: skip
    try:
        started = time.monotonic()
        with collected("shijhon.views.radio") as lines:
            songs = [s["id"] for s in similar(listener, id=sid(seed), count=50)]
        took = time.monotonic() - started
        assert until(lambda: saved_at(world, key + radio_module.WITHOUT_LASTFM) is not None, 60)
        whole = [s["id"] for s in similar(listener, id=sid(seed), count=50)]
    finally:
        listener.close()
        additions.budget = budget
        replay.slow.clear()
    print(f"radio timing: unknown song, cold artist radio: {took:.2f}s, {len(songs)} songs")
    tops = {f"sh.tr.demo.{t['ref']['id']}" for t in band_top}
    asked = len(listenbrainz.requests)  # (its steps for the song, at one a second)
    assert songs and set(songs) <= tops - {sid(seed)}
    assert took < 3.5, took  # (ListenBrainz's answer and a top songs request, not 4.5 s)
    assert asked > 0
    assert any("the sources' 0 and the artist's top songs" in line for line in lines)
    assert len(whole) > len(songs)  # (the artist's radio, with the similar artists' songs)


def test_a_song_with_few_similar_songs_answers_with_them_then_its_artist_s_top_songs(
    world: DeliveryWorld, replay: Replay, listenbrainz: FakeListenBrainz, radio: Radio
) -> None:
    """ListenBrainz knows three songs similar to it: the radio does not wait for the
    artist's radio that fills them up - those three first, then the artist's top songs."""
    seed = BAND_SONGS["Golden Pilots"]
    key = f"demo.xx:radio:song:demo:{seed['ref']['id']}"
    band_top = fixture("top-songs-band")["body"]
    listenbrainz.song(
        BAND,
        seed["title"],
        [("Silas Prescott", "Glass Stones"), (BAND, "Burning Engines"), (BAND, "Distant")],
    )
    others = [f"Invented Peer {n}" for n in range(13)]
    listenbrainz.artist(BAND, [t["title"] for t in band_top[:5]], [OKAFOR, *others])
    forget(world, key, BAND_KEY, BAND_SIMILAR_KEY)
    additions = world.services.additions
    assert additions is not None
    budget, additions.budget = additions.budget, 6.0
    replay.slow["search"] = 0.5
    listener = SubsonicClient(
        world.server.base_url, "listener", "invented-listener-password", headers=HOST,
        client="Radio",
    )  # fmt: skip
    try:
        with collected("shijhon.views.radio") as lines:
            started = time.monotonic()
            songs = [s["id"] for s in similar(listener, id=sid(seed), count=50)]
            took = time.monotonic() - started
        assert until(lambda: saved_at(world, key + radio_module.WITHOUT_LASTFM) is not None, 60)
    finally:
        listener.close()
        additions.budget = budget
        replay.slow.clear()
    print(f"radio timing: three similar songs, cold artist radio: {took:.2f}s, {len(songs)}")
    first = [sid(PRESCOTT["Glass Stones"]), sid(BAND_SONGS["Burning Engines"])]
    first.append(sid(BAND_SONGS["Distant"]))
    assert songs[:3] == first
    tops = {f"sh.tr.demo.{t['ref']['id']}" for t in band_top}
    assert songs[3:] and set(songs[3:]) <= tops - {sid(seed)} and len(set(songs)) == len(songs)
    assert took < 4.0, took
    assert any("the sources' 3 and the artist's top songs" in line for line in lines)


# --- a radio of nothing, a joined credit ------------------------------------------------


def as_listener_of(world: DeliveryWorld, ident: str, method: str = "getSimilarSongs2") -> Any:
    """What the account without a Last.fm key is answered for an item."""
    listener = SubsonicClient(
        world.server.base_url, "listener", "invented-listener-password", headers=HOST,
        client="Radio",
    )  # fmt: skip
    try:
        if method.startswith("getArtistInfo"):
            return info(listener, method, id=ident)
        return similar(listener, method, id=ident)
    finally:
        listener.close()


def forget_listened(world: DeliveryWorld) -> None:
    """ListenBrainz's answers as never kept (it keeps "nothing known" for a day)."""
    listening = world.services.listenbrainz
    assert listening is not None

    async def clear() -> None:
        for kept in (listening._exact, listening._songs, listening._artists):
            kept.clear()
        for cache in (
            listening._search,
            listening._similar_songs,
            listening._artist_ids,
            listening._similar_artists,
        ):
            cache.cache_clear()

    world.server.call(clear)


def save_empty(world: DeliveryWorld, key: str) -> None:
    """A list of nothing saved under ``key`` just now (as an earlier version saved them)."""

    async def write() -> None:
        await world.services.store.execute(
            "INSERT INTO discographies (key, releases, fetched_at) VALUES (?, '[]', ?)"
            " ON CONFLICT (key) DO UPDATE SET releases = '[]', fetched_at = excluded.fetched_at",
            [key, time.time()],
        )

    world.server.call(write)


KESSEL_KEY = "demo.xx:radio:named:mirakessel:lowceiling"


def test_a_radio_of_nothing_is_not_saved_and_is_made_again_on_the_next_request(
    world: DeliveryWorld, listenbrainz: FakeListenBrainz, radio: Radio
) -> None:
    """Nothing is known of a song only the library has: Navidrome's answer, and nothing is
    saved - a list of nothing saved earlier is not shown either -, so once ListenBrainz
    knows the song its radio is made at the next request."""
    key = KESSEL_KEY + radio_module.WITHOUT_LASTFM
    kessel_similar = "demo.xx:radio:similar:mirakessel" + radio_module.WITHOUT_LASTFM
    forget(world, KESSEL_KEY, "demo.xx:radio:artist:mirakessel", kessel_similar[: -len(
        radio_module.WITHOUT_LASTFM)])  # fmt: skip
    seed = only_ours(world)
    theirs = navidrome_s(world, seed)
    assert {s["id"] for s in as_listener_of(world, seed)} == theirs
    assert saved_at(world, key) is None and saved_at(world, kessel_similar) is None
    # As an earlier version did: the list of nothing saved, fresh. ListenBrainz learns the song.
    save_empty(world, key)
    save_empty(world, kessel_similar)
    listenbrainz.song(
        KESSEL, "Low Ceiling", [(BAND, "Burning Engines"), ("Silas Prescott", "Glass Stones")]
    )
    forget_listened(world)
    songs = [s["id"] for s in as_listener_of(world, seed)]
    assert songs[:2] == [sid(BAND_SONGS["Burning Engines"]), sid(PRESCOTT["Glass Stones"])]
    assert until(lambda: saved_refs(world, key) != [], 15)
    assert saved_refs(world, key)[:2] == [
        BAND_SONGS["Burning Engines"]["ref"]["id"],
        PRESCOTT["Glass Stones"]["ref"]["id"],
    ]


def test_a_joined_credit_with_a_refused_key_gets_the_radio_of_its_catalog_artist(
    world: DeliveryWorld,
    client: SubsonicClient,
    lastfm: FakeLastFm,
    listenbrainz: FakeListenBrainz,
    radio: Radio,
) -> None:
    """The owner's case (2026-12-07): Last.fm refuses the key, the library song is credited
    to a joined text no catalog confirms ("Uma Okafor, Kael Tarrow", one artist in the
    library), and ListenBrainz knows the song only by its first name, with nothing similar.
    Its radio is that first artist's: its top songs and those of the artists similar to it,
    saved; the joined artist's radio and similar artists are the same artist's."""
    joined = fold(JOINED)
    song_key = f"demo.xx:radio:named:{joined}:{fold('Lantern Duet')}"
    artist_key = f"demo.xx:radio:artist:{joined}"
    similar_key = f"demo.xx:radio:similar:{joined}"
    forget(world, song_key, artist_key, similar_key, OKAFOR_KEY, OKAFOR_SIMILAR_KEY)
    band = [f"sh.tr.demo.{row['ref']['id']}" for row in fixture("top-songs-band")["body"]]
    listenbrainz.song(OKAFOR, "Lantern Duet")  # (known by the first name alone: nothing similar)
    listenbrainz.artist(OKAFOR, [t["title"] for t in OKAFOR_TOP[:5]], [BAND, "Kael Tarrow"])
    direct = world.nd.client(headers=HOST, client="Radio")
    found = direct.ok("search3", {"query": "Lantern Duet", "artistCount": 0})
    entry = found["searchResult3"]["song"][0]
    assert entry["artist"] == JOINED and len(entry.get("artists") or [entry]) == 1
    seed, joined_artist = entry["id"], entry["artistId"]
    own = [linked_song(world, s["ref"]["id"]) or sid(s) for s in OKAFOR_TOP]
    expected = [
        i for pair in zip(own, band[: radio_module.THEIR_SONGS], strict=False) for i in pair
    ]
    expected += own[radio_module.THEIR_SONGS :]
    history = world.services.playlists.history  # type: ignore[union-attr]
    history.refusals.forget(SecretStr(KEY))
    lastfm.refuse = True
    try:
        songs = [s["id"] for s in similar(client, id=seed)]
        assert history.refusals.refused(SecretStr(KEY))
        assert songs[:4] == expected[:4] and len(songs) == 4  # two per artist
        ending = radio_module.WITHOUT_LASTFM
        assert until(lambda: saved_at(world, song_key + ending) is not None, 15)
        assert saved_at(world, OKAFOR_SIMILAR_KEY + ending) is not None
        # ListenBrainz was asked for the song by its whole credit, then by its first name.
        bodies = [a.body for a in listenbrainz.asked("/acr-lookup")]
        names = [row["artist_credit_name"] for body in bodies for row in body]
        assert JOINED in names and OKAFOR in names
        # The joined artist's radio is its catalog artist's too, the same for the listener.
        artist_songs = [s["id"] for s in similar(client, id=joined_artist)]
        assert artist_songs[: len(expected)] == expected
        assert [s["id"] for s in as_listener_of(world, joined_artist)][: len(expected)] == (
            expected
        )
        # Its similar artists: those of its catalog artist (made for the next view).
        info(client, "getArtistInfo2", id=joined_artist)
        assert until(lambda: saved_at(world, similar_key + ending) is not None, 15)
        shown = info(client, "getArtistInfo2", id=joined_artist)["similarArtist"]
        assert [a["name"] for a in shown] == [BAND]
    finally:
        lastfm.refuse = False
        history.refusals.forget(SecretStr(KEY))

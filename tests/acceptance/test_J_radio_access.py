"""Suite J (continued) - radio and similar artists respect what Navidrome lets a caller see.

Navidrome can hold several libraries, each granted to some accounts. A radio, or an
artist's similar artists, of a library item is made only for a caller Navidrome shows that
item to: for anyone else the answer is Navidrome's own (its "not found"), and nothing about
the item is asked of Last.fm, ListenBrainz or the catalog - also when a list for it is
saved, and also after the caller lost the grant.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from shijhon.config import ListenBrainzSettings
from shijhon.playlists.model import Connection
from tests.acceptance.test_J_radio import BAND, BAND_SONGS, HOST, OWNED, TERMS, sid
from tests.conftest import NavidromeFactory
from tests.harness.collection import prepare_collection
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.fake_lastfm import KEY, FakeLastFm
from tests.harness.library import Album, Track, write_album
from tests.harness.replay import Replay
from tests.harness.subsonic import SubsonicClient

HIDDEN = Album(
    "Hidden Artist", "Hidden Album", (Track("Secret Song", 1), Track("Second Secret", 2))
)
PASSWORD = "invented-grantee-password"


@pytest.fixture(scope="module")
def replay() -> Replay:
    replay = Replay()
    replay.aliases[f"{BAND} Burning Engines".lower()] = TERMS["search-anniversary"]
    return replay


@pytest.fixture(scope="module")
def lastfm() -> FakeLastFm:
    lastfm = FakeLastFm()
    lastfm.tracks[("Hidden Artist", "Secret Song")] = [(BAND, "Burning Engines")]
    lastfm.artists["Hidden Artist"] = [BAND]
    return lastfm


@pytest.fixture(scope="module")
def world(
    navidrome_factory: NavidromeFactory,
    tmp_path_factory: pytest.TempPathFactory,
    replay: Replay,
    lastfm: FakeLastFm,
) -> Iterator[DeliveryWorld]:
    nd = navidrome_factory()
    write_album(nd.music, OWNED)
    foreign = nd.root / "foreign-music"
    foreign.mkdir()
    write_album(foreign, HIDDEN)
    library = nd.native("POST", "library", json={"name": "Foreign", "path": str(foreign)})
    nd.scan(full=True)
    users = {name: nd.create_user(name, PASSWORD) for name in ("grantee", "outsider")}
    nd.native("PUT", f"user/{users['outsider']}/library", json={"libraryIds": [1]})
    with delivery_world(nd, tmp_path_factory.mktemp("access"), catalog=replay.catalog()) as w:
        prepare_collection(nd, w.server)
        playlists = w.services.playlists
        assert playlists is not None

        async def connect() -> None:
            for name, user_id in users.items():
                await playlists.repo.connect(
                    Connection(
                        user_id=user_id,
                        username=name,
                        token=SecretStr("invented-token"),
                        salt=SecretStr("invented-salt"),
                        history_key=SecretStr(KEY),
                    )
                )
            await playlists.history.http.aclose()
            playlists.history.http = httpx.AsyncClient(transport=lastfm.transport())

        w.server.call(connect)
        listening = w.services.listenbrainz
        assert listening is not None
        listening.settings = ListenBrainzSettings(enabled=False)
        w.foreign = int(library.json()["id"])  # type: ignore[attr-defined]
        w.users = users  # type: ignore[attr-defined]
        yield w


def hidden(world: DeliveryWorld) -> dict[str, Any]:
    songs = world.nd.native("GET", "song", params={"_sort": "id", "_end": 500}).json()
    return next(s for s in songs if s["title"] == "Secret Song")


def as_user(world: DeliveryWorld, name: str) -> SubsonicClient:
    return SubsonicClient(world.server.base_url, name, PASSWORD, headers=HOST, client="Radio")


def directly(world: DeliveryWorld, name: str) -> SubsonicClient:
    return SubsonicClient(world.nd.base_url, name, PASSWORD, headers=HOST, client="Radio")


def test_a_saved_radio_is_not_shown_once_the_caller_lost_the_song(
    world: DeliveryWorld,
    lastfm: FakeLastFm,
) -> None:
    song = hidden(world)["id"]
    users: dict[str, str] = world.users  # type: ignore[attr-defined]
    grantee, direct = as_user(world, "grantee"), directly(world, "grantee")
    try:
        found = grantee.ok("getSimilarSongs2", {"id": song})["similarSongs2"]["song"]
        assert sid(BAND_SONGS["Burning Engines"]) in [s["id"] for s in found]  # made, saved
        world.nd.native("PUT", f"user/{users['grantee']}/library", json={"libraryIds": [1]})
        sent = len(lastfm.requests)
        for method in ("getSimilarSongs", "getSimilarSongs2"):
            ours = grantee.request(method, {"id": song})
            own = direct.request(method, {"id": song})
            assert ours.content == own.content and b'"code":70' in own.content, method
        assert len(lastfm.requests) == sent
    finally:
        libraries = [1, world.foreign]  # type: ignore[attr-defined]
        world.nd.native("PUT", f"user/{users['grantee']}/library", json={"libraryIds": libraries})
        grantee.close()
        direct.close()


def test_nothing_is_asked_for_an_item_the_caller_cannot_see(
    world: DeliveryWorld,
    lastfm: FakeLastFm,
    replay: Replay,
) -> None:
    song = hidden(world)

    async def forget() -> None:  # (no list saved for it: one would be made and saved)
        await world.services.store.execute("DELETE FROM discographies WHERE key LIKE '%:radio:%'")

    world.server.call(forget)
    outsider, direct = as_user(world, "outsider"), directly(world, "outsider")
    sent, before = len(lastfm.requests), replay.api_requests
    try:
        for ident in (song["artistId"], song["albumId"], song["id"]):
            for method in ("getArtistInfo", "getArtistInfo2", "getSimilarSongs2"):
                ours = outsider.request(method, {"id": ident})
                assert ours.content == direct.request(method, {"id": ident}).content
        time.sleep(1.0)  # (a list made behind an answer would have asked by now)
    finally:
        outsider.close()
        direct.close()
    assert len(lastfm.requests) == sent and replay.api_requests == before

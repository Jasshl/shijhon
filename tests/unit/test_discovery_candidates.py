"""Discovery sources with a disposable owner-scoped library and invented music."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from aiolimiter import AsyncLimiter
from pydantic import SecretStr

from shijhon.config import ListenBrainzSettings
from shijhon.playlists.candidates import candidates
from shijhon.playlists.discovery import history_inputs, suggestions
from shijhon.playlists.discovery_cache import DiscoveryCache
from shijhon.playlists.listenbrainz import ListenBrainz
from shijhon.playlists.model import Definition, Suggestion, Track, music_key
from shijhon.playlists.presets import preset_definition
from shijhon.playlists.service import Playlists
from shijhon.taste.tuning import DAY
from tests.harness.fake_listenbrainz import TOKEN, Asked, FakeListenBrainz, mbid
from tests.unit.test_listening_sources import Navidrome, choose
from tests.unit.test_playlist_requests import service_at
from tests.unit.test_taste import World

pytestmark = pytest.mark.anyio
OWNER = "owner"


@pytest.fixture
async def music(tmp_path: Path) -> Any:
    async with service_at(tmp_path / "db", ai=False) as service:
        world = World(service.repo.store)
        world.now = time.time()
        service.taste = world.taste
        service.history.steering = world.steering
        for ident, album, artist, title in (
            ("one", "a", "Cloud Orchard", "Morning"),
            ("two", "a", "Cloud Orchard", "Midday"),
            ("three", "b", "River Glass", "Nightfall"),
            ("four", "b", "River Glass", "Lanterns"),
            ("five", "c", "Ink Valley", "Open Door"),
            ("six", "d", "Other Account", "Old Bridge"),
        ):
            await world.song(ident, album, [(f"artist-{album}", artist)])
            await world.store.execute(
                "UPDATE collection_tracks SET title=?,album=?,"
                "metadata=json_set(metadata,'$.genre','Jangle') WHERE song_id=?",
                [title, f"Album {album}", ident],
            )
        await world.store.execute(
            "INSERT INTO collection_favorites VALUES ('owner','1','song','three'),"
            " ('other','1','song','six')"
        )
        yield service


async def test_hidden_gems_keeps_album_evidence_outside_the_song_limit(
    music: Playlists, monkeypatch: pytest.MonkeyPatch
) -> None:
    from shijhon.playlists.presets import fits

    monkeypatch.setattr("shijhon.playlists.candidates.LIBRARY_SONGS", 2)
    connection = await choose(music, tags_source="none")
    rules = preset_definition("hidden_gems")
    store = music.repo.store
    now = time.time()
    await store.execute(
        "INSERT INTO collection_history(owner_id,library_id,track_key,added_at,played_at)"
        " VALUES('owner','1','k-one',0,?),('owner','1','k-three',0,?),"
        " ('other','1','k-two',0,?)",
        [now, now, now],
    )
    songs = await candidates(music, connection, rules, [], local=True)
    assert {s.track.id for s in songs if s.track and fits(rules, s)} == {"two", "four"}
    # A favorite also played counts once. The other user's play counts nowhere.
    assert [s.wanted["score"] for s in songs if s.album_played] == [1, 1]


async def test_playable_suggestions_when_recent_plays_fill_the_library_limit(
    music: Playlists, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("shijhon.playlists.candidates.LIBRARY_SONGS", 2)
    connection = await choose(music, tags_source="none")
    now = time.time()
    await music.repo.store.execute(
        "INSERT INTO collection_history(owner_id,library_id,track_key,added_at,played_at)"
        " VALUES('owner','1','k-one',0,?),('owner','1','k-three',0,?),"
        " ('other','1','k-two',0,?)",
        [now, now, now],
    )
    picks = await suggestions(music, connection, 6, playable=True)
    assert {t.id for t in picks} == {"two", "four"}
    assert all(t.reason == "From an album you started" for t in picks)
    await music.repo.store.execute(
        "INSERT INTO collection_history(owner_id,library_id,track_key,added_at,played_at)"
        " VALUES('owner','1','k-four',0,?)",
        [now - 100 * DAY],
    )
    await music.taste.steering.steer(OWNER, "hide", "album", "a", source="dashboard")
    picks = await suggestions(music, connection, 6, playable=True)
    assert [(t.id, t.source) for t in picks] == [("four", "forgotten")]


async def test_discovery_normalizes_repeated_plays_off_the_event_loop(
    music: Playlists, monkeypatch: pytest.MonkeyPatch
) -> None:
    connection = await choose(music, tags_source="none")
    now = time.time()
    async with music.repo.store.transaction() as db:
        await db.executemany(
            "INSERT INTO taste_plays(owner_id,played_at,song_id,via)"
            " VALUES ('owner',?,'one','scrobble')",
            [(now - i * DAY,) for i in range(120)],
        )
    loop = threading.get_ident()
    calls = []

    def key(artist, title):
        if title == "Morning":
            calls.append(threading.get_ident())
        return music_key(artist, title)

    monkeypatch.setattr("shijhon.playlists.candidates.music_key", key)
    monkeypatch.setattr("shijhon.playlists.discovery.music_key", key)
    monkeypatch.setattr("shijhon.playlists.history.music_key", key)
    listens, _, recent, _ = await history_inputs(music, connection, Definition(exclude_days=7), "")
    assert len(listens) == 120 and recent == {music_key("Cloud Orchard", "Morning")}
    assert calls and loop not in calls
    calls.clear()
    picks = await suggestions(music, connection, 6, playable=True)
    assert "two" in {t.id for t in picks}
    assert calls and loop not in calls and len(calls) < 5


async def test_default_history_blends_only_residual_native_plays(music: Playlists) -> None:
    client = Navidrome()
    now = int(time.time())
    client.play("Album a", "one", "Cloud Orchard", "Morning", 5, now)
    client.play("Album b", "three", "River Glass", "Nightfall", 3, now - DAY)
    music.client.call = client  # type: ignore[method-assign]
    logs = music.taste.logs
    logs.played(OWNER, "player", [("one", now - 10), ("one", now - 2 * DAY)], "scrobble")
    logs.played("other", "player", [("six", now - 50)], "scrobble")
    await logs.flush()
    connection = await music.connection(OWNER)
    plays, _ = await music.history.sync(connection)
    assert [(s["id"], s["plays"]) for s in plays] == [
        ("one", 1),
        ("three", 3),
        ("one", 1),
        ("one", 3),
    ]
    assert plays[-1]["at"] == now - 2 * DAY
    client.calls.clear()
    observed, _ = await music.history.sync(connection, observed_only=True)
    assert [(s["id"], s["plays"]) for s in observed] == [("one", 1), ("one", 1)]
    assert not client.calls
    logs.played(OWNER, "player", [("five", now - 100 * DAY)], "scrobble")
    await logs.flush()
    client.calls.clear()
    plays, _ = await music.history.sync(connection)
    assert [(s["id"], s["plays"]) for s in plays] == [("one", 1), ("one", 1), ("five", 1)]
    observed, _ = await music.history.sync(connection, observed_only=True)
    assert [s["id"] for s in observed] == ["one", "one"]
    await music.taste.store.execute(
        "INSERT INTO collection_history(owner_id,library_id,track_key,added_at,played_at)"
        " VALUES('owner','1','k-three',0,?)",
        [now - DAY],
    )
    explicit = connection.model_copy(update={"listens_source": "navidrome"})
    assert [s["id"] for s in await music.history.local_plays(explicit)] == ["three"]
    assert not client.calls
    await music.taste.steering.set_preferences(
        OWNER,
        stop_learning=True,
        new_music="rolling",
        mix_percent=80,
        prompt_percent=90,
        agent_percent=90,
    )
    assert (await music.history.sync(connection))[0] == []
    assert await music.history.local_plays(connection) == []
    assert not client.calls


async def test_album_depth_across_views_loves_hides_and_no_remote_calls(music: Playlists) -> None:
    connection = await music.connection(OWNER)
    fake = FakeListenBrainz()
    music.history.listenbrainz = ListenBrainz(ListenBrainzSettings(), transport=fake.transport())
    taste = music.taste
    taste.logs.played(
        OWNER, "player", [("one", time.time() - DAY), ("five", time.time() - 110 * DAY)], "scrobble"
    )
    await taste.logs.flush()
    loved = Track(id="sh.tr.demo.dawn", title="Dawn", artist="Prairie Glade", release="demo:album")
    await taste.steering.steer(OWNER, "love", "song", loved.id, source="dashboard", track=loved)

    async def picks() -> dict[str, Any]:
        pool = await candidates(music, connection, Definition(), [], local=True, loves=(loved.id,))
        return {s.track.id: s for s in pool if s.track}

    known = await picks()
    assert set(known) == {"two", "three", "four", "five", loved.id}
    assert known["two"].album_played and not known["two"].new_artist
    assert known["four"].tags == {"jangle": 1}
    assert known["five"].source == "forgotten" and not known["five"].new_song
    assert known[loved.id].loved and known[loved.id].track == loved
    await taste.steering.steer(OWNER, "hide", "album", "a", source="dashboard")
    await taste.steering.steer(OWNER, "hide", "artist", "artist-b", source="dashboard")
    assert set(await picks()) == {"five", loved.id}
    assert not fake.requests
    assert not await taste.store.fetchall("SELECT * FROM discovery_cache")


async def test_stop_learning_leaves_explicit_preferences_only(music: Playlists) -> None:
    connection = await music.connection(OWNER)
    taste = music.taste
    await taste.store.execute(
        "INSERT INTO collection_history(owner_id,library_id,track_key,added_at,played_at)"
        " VALUES('owner','1','k-one',0,?)",
        [time.time()],
    )
    choices = await candidates(music, connection, Definition(), [], local=True)
    assert "two" in {s.track.id for s in choices if s.track}
    await taste.steering.set_preferences(
        OWNER,
        stop_learning=True,
        new_music="rolling",
        mix_percent=80,
        prompt_percent=90,
        agent_percent=90,
    )
    choices = await candidates(music, connection, Definition(), [], local=True)
    assert {s.track.id for s in choices if s.track} == {"three", "four"}
    assert all(s.last_played is None and s.new_song is None for s in choices)


class ArtistMusic(FakeListenBrainz):
    def _answer(self, asked: Asked) -> Any:
        if asked.path.startswith("/1/popularity/top-recordings-for-artist/"):
            assert asked.host == "api.listenbrainz.org"
            assert asked.headers.get("authorization") == f"Token {TOKEN}"
            chosen = asked.path.endswith(mbid("artist", "Cloud Orchard"))
            return [
                {
                    "artist_name": "Cloud Orchard" if chosen else "Loam Wood",
                    "recording_name": "Evening" if chosen else "Hollow",
                    "total_listen_count": 500,
                }
            ]
        if asked.path == "/1/popularity/recording":
            return [
                {"recording_mbid": m, "total_listen_count": 36}
                for m in asked.body["recording_mbids"]
            ]
        if asked.path == "/ws/2/recording":
            assert asked.host == "musicbrainz.org"
            return {
                "count": 1,
                "recordings": [
                    {
                        "id": mbid("recording", "New"),
                        "title": "New",
                        "artist-credit": [{"name": "Tin Orchard"}],
                    }
                ],
            }
        if asked.path == "/ws/2/artist":
            return {"artists": [{"name": "Tin Orchard", "id": mbid("artist", "Tin Orchard")}]}
        return super()._answer(asked)


async def test_artist_and_song_sources_cached_across_mixes(music: Playlists) -> None:
    connection = await choose(music, tags_source="none")
    fake = ArtistMusic()
    fake.artist("Cloud Orchard", ["Morning"], ["Loam Wood"])
    fake.song("Cloud Orchard", "Morning", [("Quiet Shore", "Ocean")])
    listening = ListenBrainz(
        ListenBrainzSettings(token=SecretStr(TOKEN)), transport=fake.transport()
    )
    listening.pace = AsyncLimiter(10000, 1)
    music.history.listenbrainz = listening
    music.client.call = Navidrome()  # type: ignore[method-assign]
    music.sound = AsyncMock()
    music.sound.similar.return_value = ["four", "six"]
    definition = Definition(seed_songs=[Suggestion(artist="Cloud Orchard", title="Morning")])
    heard = [
        {
            "id": "one",
            "at": time.time() - DAY,
            "artist": "Cloud Orchard",
            "title": "Morning",
            "album": "Album a",
        }
    ]
    music.taste.logs.played(OWNER, "player", [("one", heard[0]["at"])], "scrobble")
    await music.taste.logs.flush()
    pool = await candidates(music, connection, definition, heard)
    picks = {s.wanted["title"]: s for s in pool}
    assert picks["Hollow"].source == "similar" and picks["Hollow"].new_artist
    assert picks["Hollow"].neighbor == 1 and picks["Hollow"].popularity == 500
    assert picks["Evening"].source == "deeper" and not picks["Evening"].new_artist
    assert picks["Ocean"].source == "together" and picks["Ocean"].support == 1
    assert picks["Lanterns"].source == "sound"
    assert "Old Bridge" not in picks
    assert all(
        "authorization" not in r.headers or r.host == "api.listenbrainz.org" for r in fake.requests
    )
    await listening.aclose()
    fake.requests.clear()
    music.history.listenbrainz = ListenBrainz(
        ListenBrainzSettings(token=SecretStr(TOKEN)), transport=fake.transport()
    )
    cached = await candidates(music, connection, definition, heard, local=True)
    assert {"Ocean", "Evening", "Hollow"} <= {s.wanted["title"] for s in cached}
    assert [s.track.id for s in cached if s.source == "sound"] == ["four"]
    assert music.history.sound_cache.read("other", music.sound, ["one", "three"]) == []
    assert music.history.sound_cache.read(OWNER, music.sound, ["three"]) == []
    assert music.history.sound_cache.read(OWNER, AsyncMock(), ["one", "three"]) == []
    assert fake.requests == []
    assert music.sound.similar.await_count == 1


class WeeklyMusic(ArtistMusic):
    def _answer(self, asked: Asked) -> Any:
        if asked.path == "/1/popularity/artist":
            assert asked.host == "api.listenbrainz.org"
            assert "authorization" not in asked.headers
            assert set(asked.body) == {"artist_mbids"}
            return [
                {
                    "artist_mbid": ident,
                    "total_user_count": 250_000 if ident == mbid("artist", "Loam Wood") else 125,
                }
                for ident in reversed(asked.body["artist_mbids"])
            ]
        return super()._answer(asked)


async def test_weekly_follows_artist_and_song_connections_and_reuses_public_counts(
    music: Playlists,
) -> None:
    connection = await choose(music, tags_source="none")
    fake = WeeklyMusic()
    await music.repo.store.execute(
        "INSERT INTO collection_favorites VALUES('owner','1','album','c')"
    )
    fake.artist("Cloud Orchard", ["Morning"], ["Loam Wood", "Ink Valley"])
    guest = "Quiet Shore feat. Cloud Orchard"
    fake.song("Cloud Orchard", "Morning", [(guest, "Ocean")])
    fake.song(
        guest, "Ocean", artists=[mbid("artist", "Quiet Shore"), mbid("artist", "Cloud Orchard")]
    )
    listening = ListenBrainz(
        ListenBrainzSettings(token=SecretStr(TOKEN)), transport=fake.transport()
    )
    listening.pace = AsyncLimiter(10000, 1)
    music.history.listenbrainz = listening
    music.client.call = Navidrome()  # type: ignore[method-assign]
    rules = preset_definition("discover_weekly").model_copy(
        update={"seed_songs": [Suggestion(artist="Cloud Orchard", title="Morning")]}
    )
    for local in (False, True):
        pool = await candidates(music, connection, rules, [], local=local)
        picks = {s.wanted["title"]: s for s in pool}
        assert picks["Hollow"].listeners == 250_000
        assert picks["Ocean"].listeners == picks["Open Door"].listeners == 125
        assert picks["Ocean"].familiar_guest
        assert {picks[t].seed_artist for t in ("Hollow", "Ocean", "Open Door")} == {"cloudorchard"}
        assert picks["Open Door"].source == "library"
        assert "seed_artist" not in picks["Ocean"].wanted
        if local:
            assert fake.requests == []
        else:
            ids = [m for r in fake.asked("/1/popularity/artist") for m in r.body["artist_mbids"]]
            assert sorted(ids) == sorted(
                mbid("artist", a) for a in ("Quiet Shore", "Ink Valley", "Loam Wood")
            )
            fake.requests.clear()
    await candidates(music, connection, rules, [])
    assert not fake.asked("/1/popularity/artist")
    await listening.aclose()


async def test_weekly_uses_local_connections_without_contacting_disabled_sources(
    music: Playlists,
) -> None:
    fake = WeeklyMusic()
    music.history.listenbrainz = ListenBrainz(ListenBrainzSettings(), transport=fake.transport())
    connection = await choose(music, similar_source="navidrome", tags_source="none")
    native = Navidrome()
    native.similar["one"] = [{"id": "unknown", "artist": "New Island", "title": "Cove"}]
    music.client.call = native  # type: ignore[method-assign]
    listens = [{"id": "one", "artist": "Cloud Orchard", "title": "Morning", "at": time.time()}]
    pool = await candidates(music, connection, preset_definition("discover_weekly"), listens)
    item = next(s for s in pool if s.wanted["title"] == "Cove")
    assert item.seed_artist == "cloudorchard" and item.listeners is None
    assert not fake.requests
    await music.history.listenbrainz.aclose()


async def test_weekly_artist_counts_are_batched_and_deduplicated(
    music: Playlists,
) -> None:
    from shijhon.playlists.listenbrainz import LOOKUP_ROWS

    fake = WeeklyMusic()
    listening = ListenBrainz(ListenBrainzSettings(), transport=fake.transport())
    listening.pace = AsyncLimiter(10000, 1)
    leads = {f"lead {i}": mbid("artist", f"lead {i}") for i in range(LOOKUP_ROWS + 1)}
    leads["second name"] = leads["lead 0"]
    songs = {lead: (lead, "Morning") for lead in leads}
    cache = DiscoveryCache(music.repo.store)
    results = {}
    await cache.artist_listeners(listening, songs, leads, results)
    assert list(results.values()) == [125] * len(songs)
    assert [len(r.body["artist_mbids"]) for r in fake.requests] == [LOOKUP_ROWS, 1]
    await listening.aclose()


async def test_weekly_keeps_completed_batches_on_timeout_and_handles_unknown_counts(
    music: Playlists, monkeypatch: pytest.MonkeyPatch
) -> None:
    import anyio

    from shijhon.playlists.candidates import WeeklyArtists, _popularity
    from tests.unit.test_discovery_ranking import song

    monkeypatch.setattr("shijhon.playlists.discovery_cache.LOOKUP_ROWS", 2)
    monkeypatch.setattr("shijhon.playlists.candidates.OPTIONAL_SECONDS", 0.1)
    weekly = WeeklyArtists()
    pool = [song(i) for i in range(3)]
    for candidate in pool:
        weekly.classify(candidate)
        weekly.mbids[candidate.weekly_lead] = mbid("artist", candidate.weekly_lead)
    calls = 0

    async def listeners(ids):
        nonlocal calls
        calls += 1
        if calls > 1:
            await anyio.sleep_forever()
        return {ids[0]: 200_000, ids[1]: None}

    listening = ListenBrainz(ListenBrainzSettings(), transport=WeeklyMusic().transport())
    monkeypatch.setattr(listening, "artist_listeners", listeners)
    await _popularity(listening, DiscoveryCache(music.repo.store), weekly, pool)
    assert calls == 2 and [s.listeners for s in pool] == [200_000, None, None]
    await listening.aclose()


async def test_weekly_spreads_an_early_cutoff_across_seed_artists(
    music: Playlists, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("shijhon.playlists.candidates.DEPTH", {85: 2})
    fake = WeeklyMusic()
    fake.artist("Cloud Orchard", ["Morning"], ["Loam Wood", "Quiet Shore"])
    fake.artist("River Glass", ["Nightfall"], ["Low Water"])
    listening = ListenBrainz(
        ListenBrainzSettings(token=SecretStr(TOKEN)), transport=fake.transport()
    )
    music.history.listenbrainz = listening
    listening.pace = AsyncLimiter(10000, 1)
    music.client.call = Navidrome()  # type: ignore[method-assign]
    connection = await choose(music, tags_source="none")
    rules = preset_definition("discover_weekly").model_copy(
        update={"seed_songs": [Suggestion(artist="Cloud Orchard", title="Morning")]}
    )
    await candidates(music, connection, rules, [])
    requests = {
        r.path.rsplit("/", 1)[-1] for r in fake.asked("/1/popularity/top-recordings-for-artist/")
    }
    assert mbid("artist", "Loam Wood") in requests
    assert mbid("artist", "Low Water") in requests
    assert mbid("artist", "Quiet Shore") not in requests
    await listening.aclose()


async def test_no_token_uses_official_recordings_and_open_counts() -> None:
    fake = ArtistMusic()
    listening = ListenBrainz(ListenBrainzSettings(), transport=fake.transport())
    listening.pace = AsyncLimiter(10000, 1)
    ident = await listening.artist_id("Tin Orchard", [])
    assert await listening.top_songs(ident) == [("Tin Orchard", "New", 36)]
    assert [r.path for r in fake.requests] == [
        "/ws/2/artist",
        "/ws/2/recording",
        "/1/popularity/recording",
    ]
    assert all("authorization" not in r.headers for r in fake.requests)
    await listening.aclose()


async def test_manual_hide_never_reactivates_an_ignored_rating(music: Playlists) -> None:
    store, steering = music.taste.store, music.taste.steering
    await store.execute("INSERT INTO taste_profiles(owner_id,ratings_first) VALUES('owner',10)")
    await store.execute("INSERT INTO taste_ratings VALUES('owner','song','one',1,5,5)")
    await steering.steer(OWNER, "hide", "song", "one", source="dashboard")
    fake = ArtistMusic()
    fake.song("Cloud Orchard", "Morning", [("River Glass", "Lanterns")])
    listening = ListenBrainz(ListenBrainzSettings(), transport=fake.transport())
    listening.pace = AsyncLimiter(10000, 1)
    music.history.listenbrainz = listening
    music.client.call = Navidrome()  # type: ignore[method-assign]
    connection = await choose(music, tags_source="none")

    async def penalty() -> float:
        picks = await candidates(music, connection, Definition(), [])
        return next(c.disliked for c in picks if c.wanted["title"] == "Lanterns")

    assert await penalty() > 0
    await steering.set_rating_steering(OWNER, False, source="dashboard")
    assert await penalty() == 0
    await steering.set_earlier_ratings(OWNER, False, source="dashboard")
    await steering.set_rating_steering(OWNER, True, source="dashboard")
    assert await penalty() == 0
    assert "one" in (await steering.hidden(OWNER)).songs


async def test_musicbrainz_artist_votes_are_preserved_for_preview(music: Playlists) -> None:
    fake = FakeListenBrainz()
    fake.tagged(
        "River Glass",
        "Nightfall",
        [("Song label", 8)],
        artist_tags=[("Cloud beat", 4), ("Jangle", 3), ("seen live", 9)],
    )
    listening = ListenBrainz(ListenBrainzSettings(), transport=fake.transport())
    listening.pace = AsyncLimiter(10000, 1)
    music.history.listenbrainz = listening
    music.client.call = Navidrome()  # type: ignore[method-assign]
    connection = await choose(music, similar_source="navidrome")
    picks = await candidates(music, connection, Definition(), [])
    assert picks[0].tags == {"cloudbeat": 0.8, "jangle": 0.6}
    fake.requests.clear()
    local = await candidates(music, connection, Definition(), [], local=True)
    assert local[0].tags == picks[0].tags
    assert not fake.requests
    off = await choose(music, tags_source="none")
    local = await candidates(music, off, Definition(), [], local=True)
    assert local[0].tags == {"jangle": 1}


async def test_cold_start_uses_kept_albums_or_chosen_artists(music: Playlists) -> None:
    store = music.taste.store
    await store.execute("DELETE FROM collection_favorites WHERE owner_id='owner'")
    await store.execute("INSERT INTO collection_favorites VALUES('owner','1','album','a')")
    connection = await music.connection(OWNER)
    picks = await candidates(music, connection, Definition(), [], local=True)
    assert {s.track.id for s in picks} == {"one", "two"}
    assert all(0 < s.affinity < 1 and not s.album_played for s in picks)
    await store.execute("DELETE FROM collection_favorites WHERE owner_id='owner'")
    fake = ArtistMusic()
    listening = ListenBrainz(ListenBrainzSettings(), transport=fake.transport())
    listening.pace = AsyncLimiter(10000, 1)
    music.history.listenbrainz = listening
    connection = await choose(music, tags_source="none")
    seeded = Definition(seed_artists=["Tin Orchard"])
    picks = await candidates(music, connection, seeded, [])
    assert [(s.wanted["title"], s.source) for s in picks] == [("New", "deeper")]
    await music.taste.steering.steer(
        OWNER, "hide", "artist", "name:tinorchard", name="Tin Orchard", source="dashboard"
    )
    fake.requests.clear()
    assert await candidates(music, connection, seeded, []) == []
    assert not fake.requests


async def test_navidrome_names_outside_the_library_reach_a_finished_mix(music: Playlists) -> None:
    from shijhon.playlists.discovery import discover
    from shijhon_demo_catalog import DemoCatalog

    music.catalog = music.resolver.catalog = DemoCatalog()
    client = Navidrome()
    client.artists = [{"name": "Cloud Orchard", "id": "artist-a"}]
    await music.repo.store.execute(
        "INSERT INTO collection_favorites VALUES('owner','1','album','c')"
    )
    client.related["artist-a"] = [
        {"id": "-1", "name": "BrokenMeadow"},
        {"id": "-1", "name": "BrokenMeadow"},
        {"name": "Cloud Orchard"},
        {"name": {"text": "invalid"}},
        {"name": "Ink Valley"},
    ]
    music.client.call = client  # type: ignore[method-assign]
    connection = await choose(music, tags_source="none")
    rules = Definition(seed_artists=["Cloud Orchard"], count=10)
    selected, _ = await discover(
        music, connection, rules, [], recent=set(), repeats=set(), edits=None
    )
    asked = [params for method, params in client.calls if method == "getArtistInfo2"]
    assert {"id": "artist-a", "count": "20", "includeNotPresent": "true"} in asked
    external = [s for s in selected if s.artist == "BrokenMeadow"]
    assert external and all(s.id.startswith("sh.tr.demo.") for s in external)
    assert all(s.numbers["via_navidrome"] == 1 for s in external)
    assert all(s.reason == "Similar to Cloud Orchard" for s in external)
    assert "five" in {s.id for s in selected}
    client.calls.clear()
    local = await candidates(music, connection, rules, [], local=True)
    assert "BrokenMeadow" in {s.wanted["artist"] for s in local}
    assert not client.calls
    await music.taste.steering.steer(
        OWNER, "hide", "artist", "name:brokenmeadow", name="BrokenMeadow", source="dashboard"
    )
    assert all(
        s.wanted["artist"] != "BrokenMeadow"
        for s in await candidates(music, connection, rules, [], local=True)
    )
    assert not client.calls


async def test_catalog_discovers_artists_and_songs_without_listenbrainz(music: Playlists) -> None:
    from shijhon.catalog.base import SearchResults
    from shijhon.catalog.cache import CachedCatalog
    from shijhon.catalog.model import CatalogArtist, CatalogRef, CatalogTrack
    from shijhon_demo_catalog import DemoCatalog

    asked = []

    class Recommendations(DemoCatalog):
        async def search(self, term: str, limit: int = 20) -> SearchResults:
            if term == "Cloud Orchard":
                return SearchResults(artists=(CatalogArtist(CatalogRef("demo", "a"), term),))
            if term == "Cloud Orchard Morning":
                return SearchResults(
                    songs=(
                        CatalogTrack(CatalogRef("demo", "one"), "Morning", "Cloud Orchard", 90000),
                    )
                )
            return await super().search(term, limit)

        async def similar_artists(self, ident: str, limit: int) -> tuple[CatalogArtist, ...]:
            asked.append(ident)
            return (
                CatalogArtist(CatalogRef("other", "x"), "Wrong Catalog"),
                CatalogArtist(CatalogRef("demo", "900000205"), "BrokenMeadow"),
            )

        async def similar_songs(self, ident: str, limit: int) -> tuple[CatalogTrack, ...]:
            asked.append(ident)
            return (
                CatalogTrack(CatalogRef("demo", "one"), "Morning", "Cloud Orchard", 90000),
                CatalogTrack(CatalogRef("other", "x"), "Foreign", "Wrong Catalog", 80000),
                CatalogTrack(CatalogRef("demo", "other"), "Lights", "Still Sea", 180000),
            )

    music.catalog = CachedCatalog(Recommendations(), ttl=60)
    music.client.call = Navidrome()  # type: ignore[method-assign]
    connection = await choose(music, tags_source="none")
    rules = Definition(seed_songs=[Suggestion(artist="Cloud Orchard", title="Morning")])
    pool = await candidates(music, connection, rules, [])
    found = {c.wanted["title"]: c for c in pool if c.provider == "catalog"}
    assert asked == ["a", "one"]
    assert "Morning" not in found and "Foreign" not in found
    assert found["Burning Engines"].reason == "Similar to Cloud Orchard"
    assert found["Lights"].reason == "Similar to Morning by Cloud Orchard"
    assert found["Lights"].wanted["duration"] == 180
    assert found["Lights"].track is None
    local = await candidates(music, connection, rules, [], local=True)
    assert found.keys() == {c.wanted["title"] for c in local if c.provider == "catalog"}
    only = await choose(music, similar_source="navidrome")
    assert not any(c.provider for c in await candidates(music, only, rules, [], local=True))
    assert not any(c.provider for c in await candidates(music, only, rules, []))
    assert asked == ["a", "one"]


async def test_only_selected_lastfm_asks_for_artist_neighbors(
    music: Playlists, monkeypatch: pytest.MonkeyPatch
) -> None:
    from shijhon.playlists.similar import Similarity

    music.client.call = Navidrome()  # type: ignore[method-assign]
    await music.repo.store.execute("DELETE FROM collection_favorites")
    await music.repo.store.execute(
        "INSERT INTO collection_favorites VALUES('owner','1','album','c')"
    )
    artists = AsyncMock(return_value=["Ink Valley"])
    monkeypatch.setattr(Similarity, "lastfm_artists", artists)
    key = SecretStr("test-key")
    rules = Definition(seed_artists=["Cloud Orchard"])
    connection = await choose(music, tags_source="none", history_key=key, similar_source="lastfm")
    pool = await candidates(music, connection, rules, [])
    assert "five" in {c.track.id for c in pool if c.track}
    artists.assert_awaited_once_with(key, "Cloud Orchard", 20)
    music.history.refusals.refuse(key)
    assert "five" not in {
        c.track.id for c in await candidates(music, connection, rules, []) if c.track
    }
    artists.assert_awaited_once()


async def test_standalone_sources_are_opt_in_bounded_and_independent(
    music: Playlists, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from types import SimpleNamespace

    import anyio

    from shijhon.playlists import related

    called = []

    async def find(http, artist, title, limit):
        called.append((artist, title, limit))
        return [
            (artist, title),
            ("Quiet Shore", "Ocean"),
            ("Quiet Shore", "Ocean"),
            ("Wrong\nName", "Invalid"),
        ]

    async def fail(http, artist, limit):
        raise RuntimeError("secret-in-adapter-error")

    async def stall(http, artist, limit):
        await anyio.sleep_forever()

    choices = {
        "songs": related.Adapter(similar_songs=find),
        "broken": related.Adapter(similar_artists=fail),
        "slow": related.Adapter(similar_artists=stall),
    }
    loaded = []

    def installed(*, group, name):
        assert group == "shijhon.discovery"
        loaded.append(name)
        return [SimpleNamespace(load=lambda: choices[name])]

    monkeypatch.setattr(related, "entry_points", installed)
    music.client.call = Navidrome()  # type: ignore[method-assign]
    await music.repo.store.execute("DELETE FROM collection_favorites")
    connection = await choose(music, tags_source="none")
    rules = Definition(seed_songs=[Suggestion(artist="Cloud Orchard", title="Morning")])
    await candidates(music, connection, rules, [])
    assert not loaded
    music.settings.discovery_adapters = list(choices)
    music.settings.run_seconds = 6
    with anyio.fail_after(3):
        pool = await candidates(music, connection, rules, [])
    assert sorted(loaded) == sorted(choices)
    assert called == [("Cloud Orchard", "Morning", 20)]
    assert [c.wanted["title"] for c in pool if c.provider == "adapter.songs"] == ["Ocean"]
    assert "secret-in-adapter-error" not in caplog.text
    loaded.clear()
    await candidates(music, connection, rules, [], local=True)
    await candidates(music, connection, preset_definition("hidden_gems"), [])
    only = await choose(music, similar_source="navidrome")
    await candidates(music, only, rules, [])
    assert not loaded


async def test_named_seeds_and_catalogs_without_popularity_data(music: Playlists) -> None:
    from shijhon.catalog.model import CatalogTrack
    from shijhon_demo_catalog import DemoCatalog

    class NoCharts(DemoCatalog):
        async def top_songs(self, artist_id: str, limit: int = 10) -> tuple[CatalogTrack, ...]:
            return ()

    music.catalog = NoCharts()
    client = Navidrome()
    client.artists = [
        {"name": "Cloud Orchard", "id": "first"},
        {"name": "Cloud Orchard", "id": "second"},
    ]
    client.related["first"] = [{"name": "BrokenMeadow"}]
    music.client.call = client  # type: ignore[method-assign]
    connection = await choose(music, tags_source="none")
    rules = Definition(seed_artists=["Cloud Orchard"])
    assert not any(c.provider for c in await candidates(music, connection, rules, []))
    assert not any(p.get("id") in ("first", "second") for _, p in client.calls)
    client.artists.pop()
    found = await candidates(music, connection, rules, [])
    assert "BrokenMeadow" in {c.wanted["artist"] for c in found if c.provider == "navidrome"}


async def test_catalog_rate_limit_leaves_other_sources_and_stops_expansion(
    music: Playlists,
) -> None:
    from shijhon.catalog.base import CatalogError, SearchResults
    from shijhon.catalog.model import CatalogArtist
    from shijhon_demo_catalog import DemoCatalog

    calls = []

    class Limited(DemoCatalog):
        async def search(self, term: str, limit: int = 20) -> SearchResults:
            calls.append(term)
            raise CatalogError("rate_limited", "busy", retry_after=60)

        async def similar_artists(self, ident: str, limit: int) -> tuple[CatalogArtist, ...]:
            return ()

    music.catalog = Limited()
    client = Navidrome()
    client.related["artist-b"] = [{"name": "BrokenMeadow"}, {"name": "Ink Valley"}]
    await music.repo.store.execute(
        "INSERT INTO collection_favorites VALUES('owner','1','album','c')"
    )
    music.client.call = client  # type: ignore[method-assign]
    connection = await choose(music, tags_source="none")
    pool = await candidates(music, connection, Definition(), [])
    assert calls == ["River Glass"]
    assert "five" in {c.track.id for c in pool if c.track}

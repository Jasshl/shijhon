"""Each person's taste (``taste/``): the logs and the skips derived from them, steering
with Undo, the artist profile's evidence and affinity, a release's role and score, and
removal with the account - with invented music and stand-ins for Navidrome."""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from shijhon.collection.reasons import Reasons
from shijhon.playlists.model import ErrorAnswer, PlaylistError, SignInRefused, UpstreamUnavailable
from shijhon.proxy.params import RestCall
from shijhon.store import Store
from shijhon.taste import Steering, Taste, TasteLogs, TasteProfiles, logs, profile
from shijhon.taste.account import NotFound, NotSignedIn, Read, Unavailable, account_error
from shijhon.taste.logs import Exposure, find_skips
from shijhon.taste.profile import RETRY_SECONDS, ArtistTaste, affinity, reason
from shijhon.taste.releases import candidate, freshness, is_version, rank, role
from shijhon.taste.steering import SteeringError
from shijhon.taste.tuning import QUEUE_LIMIT
from shijhon.views.collection_requests import (
    CollectionRequests,
    _play_times,
    _playback_valid,
    _submissions,
)
from tests.unit.database import open_store

pytestmark = pytest.mark.anyio

NOW = datetime(2031, 5, 20, 12, tzinfo=UTC).timestamp()
DAY = 86400.0


def iso(days_ago: float) -> str:
    return datetime.fromtimestamp(NOW - days_ago * DAY, UTC).isoformat().replace("+00:00", "Z")


class World:
    def __init__(self, store: Store) -> None:
        self.store = store
        self.now = NOW
        self.logs = TasteLogs(store, "1", clock=lambda: self.now)
        self.steering = Steering(store, clock=lambda: self.now)
        self.answers: dict[str, Any] = {}
        self.calls: list[str] = []
        self.refused = False
        self.failing: dict[str, Exception] = {}
        self.profiles = TasteProfiles(
            store, self.steering, "1", self.account, clock=lambda: self.now
        )
        self.taste = Taste(store, self.logs, self.steering, self.profiles)

    async def account(self, owner: str) -> Read:
        if self.refused:
            raise NotSignedIn

        async def read(method: str, params: Sequence[tuple[str, str]]) -> dict[str, Any]:
            given = dict(params)
            self.calls.append(method)
            if method in self.failing:
                raise self.failing[method]
            if method == "getSong":
                found = self.answers.get(f"song.{given['id']}")
                if found is None:
                    raise NotFound
                return {"song": found}
            if method == "getAlbumList2":
                key = f"albums.{given['type']}"
                if int(given.get("offset", "0")) > 0:
                    return {"albumList2": {}}
                return {"albumList2": {"album": self.answers.get(key, [])}}
            if method == "search3":
                if int(given["songOffset"]) > 0:
                    return {"searchResult3": {}}
                return {"searchResult3": {"song": self.answers.get("songs", [])}}
            if method == "getArtists":
                artists: list[dict[str, Any]] = self.answers.get("artists", [])
                return {"artists": {"index": [{"name": "#", "artist": artists}]}}
            return {"starred2": self.answers.get("starred", {})}

        return read

    async def song(
        self,
        song_id: str,
        album_id: str,
        artists: Sequence[tuple[str, str]],
        *,
        duration: float = 200.0,
        album_artist: tuple[str, str] | None = None,
    ) -> None:
        """A song of the library index, with Navidrome's participants."""
        lead = artists[0]
        albums = album_artist or lead
        metadata = {
            "artistId": lead[0],
            "albumArtistId": albums[0],
            "albumArtist": albums[1],
            "duration": duration,
            "participants": {
                "artist": [{"id": i, "name": n} for i, n in artists],
                "albumartist": [{"id": albums[0], "name": albums[1]}],
            },
        }
        await self.store.execute(
            "INSERT INTO collection_tracks (library_id, track_key, song_id, release_key,"
            " album_id, artist_id, title, album, artist, search_text, duration, metadata,"
            " original, present, generation, indexed_at)"
            " VALUES ('1', ?, ?, 'r', ?, ?, 'T', 'A', ?, '', ?, ?, 0, 1, 'g', 0)",
            [f"k-{song_id}", song_id, album_id, lead[0], lead[1], duration, json.dumps(metadata)],
        )


@pytest.fixture
async def world(tmp_path: Path) -> Any:
    store = await open_store(tmp_path / "shijhon.sqlite3")
    try:
        yield World(store)
    finally:
        await store.close()


# --- the logs ------------------------------------------------------------------------------


async def test_reports_wait_in_memory_and_are_written_together(world: World) -> None:
    world.logs.played("u1", "Tempo", [("s1", NOW - 60), ("s2", NOW)], "scrobble")
    world.logs.now_playing("u1", "Tempo", "s3", 12.5)
    world.logs.now_playing("u1", "Tempo", "s3", -4)  # (a position that cannot be: none)
    world.logs.exposed("u1", "radio", "seed", [Exposure("s4", {"position": 0, "bad": math.nan})])
    assert await world.store.fetchall("SELECT * FROM taste_plays") == []  # nothing waited for
    assert await world.logs.flush() == 5
    plays = await world.store.fetchall("SELECT song_id, played_at, app, via FROM taste_plays")
    assert {tuple(r) for r in plays} == {
        ("s1", NOW - 60, "Tempo", "scrobble"),
        ("s2", NOW, "Tempo", "scrobble"),
    }
    now = await world.store.fetchall("SELECT song_id, position FROM taste_now_playing")
    assert [tuple(r) for r in now] == [("s3", 12.5), ("s3", None)]
    exposure = await world.store.fetchone("SELECT * FROM taste_exposures")
    assert exposure is not None and exposure["source"] == "radio"
    assert json.loads(exposure["numbers"]) == {"position": 0}
    assert await world.logs.flush() == 0


async def test_too_much_waiting_is_dropped_not_held(world: World) -> None:
    for n in range(QUEUE_LIMIT + 5):
        world.logs.now_playing("u1", "Tempo", f"s{n}", None)
    assert world.logs.dropped == 5
    assert await world.logs.flush() == QUEUE_LIMIT


async def test_a_rating_is_kept_by_what_it_rates(world: World) -> None:
    await world.song("s1", "al1", [("a1", "Mira Quill")])
    world.logs.rated("u1", "s1", 1)
    world.logs.rated("u1", "al1", 5)
    world.logs.rated("u1", "a9", 2)
    told: list[str] = []
    world.logs.rating_changed = told.append
    await world.logs.flush()
    rows = await world.store.fetchall("SELECT kind, item_id, rating FROM taste_ratings")
    assert {tuple(r) for r in rows} == {("song", "s1", 1), ("album", "al1", 5), ("artist", "a9", 2)}
    assert told == ["u1"]
    world.logs.rated("u1", "s1", 0)  # cleared: kept as cleared, to win over an older read
    await world.logs.flush()
    rows = await world.store.fetchall("SELECT item_id, rating, changed_at FROM taste_ratings")
    assert {tuple(r) for r in rows} == {("s1", 0, NOW), ("al1", 5, NOW), ("a9", 2, NOW)}


async def test_retention_keeps_plays_a_year_and_reports_ninety_days(world: World) -> None:
    world.logs.played("u1", "", [("old", NOW - 366 * DAY), ("kept", NOW - 300 * DAY)], "report")
    world.now = NOW - 91 * DAY
    world.logs.now_playing("u1", "", "old", None)
    world.now = NOW - 89 * DAY
    world.logs.now_playing("u1", "", "kept", None)
    await world.logs.flush()
    world.now = NOW
    await world.logs.maintain()
    assert [r[0] for r in await world.store.fetchall("SELECT song_id FROM taste_plays")] == ["kept"]
    assert [r[0] for r in await world.store.fetchall("SELECT song_id FROM taste_now_playing")] == [
        "kept"
    ]


def test_skips_are_songs_left_before_half_and_never_played() -> None:
    reports = [
        ("u1", "Tempo", 0.0, "a", None),
        ("u1", "Tempo", 10.0, "b", None),  # a: 10 s heard, a definite skip
        ("u1", "Tempo", 15.0, "b", None),  # (the same listening)
        ("u1", "Tempo", 75.0, "c", None),  # b: 65 s of 200, a probable skip
        ("u1", "Tempo", 85.0, "d", None),  # c: 10 s, but it was played: no skip
        ("u1", "Tempo", 300.0, "e", None),  # d: 215 s of 200, heard to the end
        ("u1", "Tempo", 320.0, "f", 5.0),  # e: the app says 5 s in, 15 s later: 20 s
        ("u1", "Other", 330.0, "g", None),  # f: another app follows, nothing to judge
        ("u2", "Tempo", 340.0, "h", None),
        ("u2", "Tempo", 345.0, "i", None),  # h: no length known, 5 s: definite
    ]
    lengths = {s: 200.0 for s in "abcdefg"}
    skips = find_skips(reports, {("u1", "c"): [80.0]}, lengths, until=1000.0)
    found = [(s.owner_id, s.song_id, s.kind, s.listened) for s in skips]
    assert found == [
        ("u1", "a", "definite", 10.0),
        ("u1", "b", "probable", 65.0),
        ("u1", "e", "definite", 20.0),
        ("u2", "h", "definite", 5.0),
    ]
    # A listening is judged only when it began by ``until``.
    assert [s.song_id for s in find_skips(reports, {}, lengths, until=5.0)] == ["a"]


async def test_skips_are_derived_once_and_stay_undone(world: World) -> None:
    for song in ("s1", "s2"):
        await world.song(song, "al", [("a1", "Mira Quill")])
    world.now = NOW - 3600
    world.logs.now_playing("u1", "Tempo", "s1", None)
    world.now = NOW - 3590
    world.logs.now_playing("u1", "Tempo", "s2", None)
    await world.logs.flush()
    world.now = NOW
    assert await world.logs.derive_skips() == 1
    assert await world.logs.derive_skips() == 0  # kept once
    skips = await world.steering.skips("u1")
    assert [(s["song_id"], s["kind"], s["undone"]) for s in skips] == [("s1", "definite", 0)]
    assert await world.steering.undo_skip("u1", "Tempo", NOW - 3600)
    await world.logs.derive_skips()
    assert (await world.steering.skips("u1"))[0]["undone"] == 1


# --- steering ------------------------------------------------------------------------------


async def test_steering_entries_carry_their_source_and_undo(world: World) -> None:
    told: list[str] = []
    world.steering.changed = told.append
    hide = await world.steering.steer("u1", "hide", "song", "s1", source="app")
    again = await world.steering.steer("u1", "hide", "song", "s1", source="agent")
    assert again.id == hide.id and again.source == "app"  # the one in effect
    boost = await world.steering.steer("u1", "boost", "artist", "a1", source="dashboard")
    off = await world.steering.steer("u1", "turn_off", "artist", "a1", source="agent")
    await world.steering.steer("u1", "boost", "genre", "Dream Pop", source="dashboard")
    entries = await world.steering.entries("u1")
    assert {(e.action, e.kind, e.item_id, e.source) for e in entries} == {
        ("hide", "song", "s1", "app"),
        ("turn_off", "artist", "a1", "agent"),  # it replaced the boost
        ("boost", "genre", "dreampop", "dashboard"),
    }
    replaced = next(e for e in await world.steering.entries("u1", undone=True) if e.id == boost.id)
    assert replaced.undone_by == "agent"
    levels = await world.steering.levels("u1")
    assert levels.artists == {"a1": 0.25} and levels.genres == {"dreampop": 1.5}
    assert world.steering.hidden_now("u1").songs == {"s1"}
    undone = await world.steering.undo("u1", hide.id, source="dashboard")
    assert undone is not None and undone.undone_by == "dashboard"
    assert await world.steering.undo("u1", hide.id, source="dashboard") is None
    assert await world.steering.undo("u2", off.id, source="dashboard") is None  # not theirs
    assert not world.steering.hidden_now("u1")
    assert told and set(told) == {"u1"}
    with pytest.raises(SteeringError):
        await world.steering.steer("u1", "boost", "song", "s1", source="app")
    with pytest.raises(SteeringError):
        await world.steering.steer("u1", "hide", "song", "s1", source="someone")


async def test_one_star_hides_while_rating_steering_is_on(world: World) -> None:
    rows = [
        ("u1", "song", "s1", 1, NOW),
        ("u1", "album", "al", 1, NOW + 10),
        ("u1", "artist", "a1", 5, NOW),
    ]
    for row in rows:
        await world.store.execute(
            "INSERT INTO taste_ratings (owner_id, kind, item_id, rating, first_seen)"
            " VALUES (?, ?, ?, ?, ?)",
            row,
        )
    await world.store.execute(
        "INSERT INTO taste_profiles (owner_id, ratings_first) VALUES ('u1', ?)", [NOW]
    )
    await world.steering.steer("u1", "not_for_me", "song", "s2", source="dashboard")
    await world.steering.load()
    hidden = world.steering.hidden_now("u1")
    assert hidden.songs == {"s1", "s2"} and hidden.albums == {"al"} and not hidden.artists
    assert hidden.hides(album="al") and not hidden.hides(song="s3", artists=["a1"])
    counts = await world.steering.ratings("u1")
    assert (counts.one_star, counts.earlier_one_star, counts.more) == (
        {"song": 1, "album": 1, "artist": 0},
        1,  # the song's was seen by the first read; the album's later
        1,
    )
    # Earlier one-stars taken back: only the later one still hides.
    await world.steering.set_earlier_ratings("u1", False, source="dashboard")
    assert world.steering.hidden_now("u1").songs == {"s2"}
    assert world.steering.hidden_now("u1").albums == {"al"}
    await world.steering.set_rating_steering("u1", False, source="agent")
    settings = await world.steering.settings("u1")
    assert (settings.rating_steering, settings.earlier_ratings, settings.source) == (
        False,
        False,
        "agent",
    )
    assert world.steering.hidden_now("u1").songs == {"s2"}  # Not for me stays
    assert world.steering.hidden_now("u1").albums == frozenset()


# --- the profile ---------------------------------------------------------------------------


def test_affinity_follows_the_formula() -> None:
    artist = ArtistTaste(
        "a1",
        "Mira Quill",
        plays=3.0,
        favorites=2.0,
        kept_albums=1,
        favorite_albums=1,
        favorite=True,
        rating=-1.5,
        skips=1.0,
    )
    expected = (
        2 * math.log(4)
        + math.log(3)
        + math.log(2)
        + 1.5 * math.log(2)
        + 2.0
        - math.log(2.5)
        - 0.5 * math.log(2)
    )
    assert affinity(artist) == pytest.approx(expected)


def test_a_reason_names_the_evidence_plainly() -> None:
    artist = ArtistTaste(
        "a1",
        "Mira Quill",
        play_count=9,
        guest_count=3,
        last_played=NOW - 5 * DAY,
        hand_favorites=2,
        bulk_favorites=4,
        featured_favorites=1,
        kept_albums=3,
    )
    today = date(2031, 5, 20)
    assert reason(artist, today) == (
        "you played Mira Quill 12 times (3 as a guest), last 5 days ago;"
        " 2 songs favorited by hand; 4 favorited songs (1 featured); 3 albums in the library"
    )
    lone = ArtistTaste("a2", "Tobin Vale", bulk_favorites=1)
    assert reason(lone, today) == "1 favorited song where Tobin Vale leads; no plays"


async def test_the_profile_weighs_each_kind_of_evidence(world: World) -> None:
    await world.song("s1", "al1", [("a1", "Mira Quill"), ("a2", "Tobin Vale")])
    await world.song("s2", "al1", [("a1", "Mira Quill")])
    await world.song("s3", "al1", [("a1", "Mira Quill")])
    await world.song("s4", "al2", [("a3", "Ines Marrow")])
    await world.song("h1", "al3", [("a2", "Tobin Vale")])
    # A favorited album keeps it whole (three songs: a kept album of Mira's).
    await world.store.execute("INSERT INTO collection_favorites VALUES ('u1', '1', 'album', 'al1')")
    world.logs.played("u1", "Tempo", [("s1", NOW - 90 * DAY), ("s2", NOW)], "scrobble")
    world.logs.now_playing("u1", "Tempo", "s4", None)
    await world.logs.flush()
    await world.store.execute(
        "INSERT INTO taste_skips VALUES ('u1', 'Tempo', ?, 's4', 'definite', 3, 0, 'unplayed')",
        [NOW],
    )
    bulk = [
        {
            "id": f"b{n}",
            "artistId": f"x{n}",
            "artists": [{"id": f"x{n}", "name": f"X{n}"}],
            "starred": iso(30),
        }
        for n in range(51)
    ]
    bulk[0]["artists"] = [{"id": "a3", "name": "Ines Marrow"}]
    bulk[0]["artistId"] = "a3"
    world.answers = {
        "starred": {
            "song": [
                *bulk,
                {
                    "id": "h1",
                    "artistId": "a2",
                    "starred": iso(2),
                    "userRating": 5,
                    "artists": [
                        {"id": "a2", "name": "Tobin Vale"},
                        {"id": "a3", "name": "Ines Marrow"},
                    ],
                },
            ],
            "artist": [{"id": "a4", "name": "Halden Row"}],
        },
        # Navidrome counted 4 plays of al1, the log holds 2: two more, before the log's.
        "albums.recent": [
            {
                "id": "al1",
                "artistId": "a1",
                "artist": "Mira Quill",
                "artists": [{"id": "a1", "name": "Mira Quill"}],
                "playCount": 4,
                "played": iso(0),
            }
        ],
        "albums.highest": [{"id": "al2", "userRating": 1}],
        "artists": [{"id": "a4", "name": "Halden Row", "userRating": 4}],
    }
    artists = await world.profiles.compute("u1", await world.account("u1"))
    mira, tobin, ines, halden = (artists[i] for i in ("a1", "a2", "a3", "a4"))
    # Mira: the play now 1, the one 90 days ago 0.5, two more before it 2 x 0.5.
    assert mira.plays == pytest.approx(2.5)
    assert (mira.play_count, mira.kept_albums, mira.last_played) == (4, 1, NOW)
    # Tobin: a guest on s1 (half of 0.5), and one song favorited by hand (3) rated 5.
    assert tobin.plays == pytest.approx(0.25) and tobin.guest_count == 1
    assert (tobin.favorites, tobin.hand_favorites, tobin.rating) == (3.0, 1, 1.0)
    # Ines: one bulk favorite (1), featured on the hand favorite (0.33 x 3), her album
    # rated one star, a definite skip today.
    assert ines.favorites == pytest.approx(1 + 0.99)
    assert (ines.bulk_favorites, ines.hand_favorites, ines.featured_favorites) == (1, 1, 1)
    assert ines.rating == -1.0 and ines.skips == pytest.approx(1.0)
    assert halden.favorite and halden.rating == 0.5
    assert mira.affinity == pytest.approx(affinity(mira), abs=1e-4)
    stored = await world.profiles.artists("u1")
    assert [a.affinity for a in stored] == sorted((a.affinity for a in stored), reverse=True)
    assert {a.artist_id for a in stored} == set(artists)
    status = await world.profiles.status("u1")
    assert status is not None and status.ratings_first == NOW and status.state == ""
    assert world.steering.hidden_now("u1").albums == {"al2"}
    # Without rating steering, ratings leave the affinity (and the one-star album hides
    # nothing).
    await world.steering.set_rating_steering("u1", False, source="dashboard")
    artists = await world.profiles.compute("u1", await world.account("u1"))
    assert artists["a2"].rating == 0.0 and artists["a3"].rating == 0.0
    assert world.calls.count("search3") == 1  # all ratings are read once a week


async def test_love_and_not_for_me_count_whatever_the_switch(world: World) -> None:
    await world.song("s1", "al1", [("a1", "Mira Quill")])
    await world.steering.steer("u1", "love", "song", "s1", source="dashboard")
    await world.steering.steer("u1", "not_for_me", "song", "s2", source="dashboard", artist_id="a2")
    await world.steering.set_rating_steering("u1", False, source="dashboard")
    artists = await world.profiles.compute("u1", None, state="sign_in")
    assert artists["a1"].rating == 1.0 and artists["a2"].rating == -0.5


async def test_without_a_sign_in_the_profile_uses_shijhons_own_records(world: World) -> None:
    await world.song("s1", "al1", [("a1", "Mira Quill")])
    await world.store.execute("INSERT INTO collection_favorites VALUES ('u1', '1', 'song', 's1')")
    world.logs.played("u1", "Tempo", [("s1", NOW)], "scrobble")
    await world.logs.flush()
    world.refused = True
    assert await world.profiles.compute_due() >= 0
    status = await world.profiles.status("u1")
    assert status is not None and status.state == "sign_in"
    mira = await world.profiles.artist("u1", "a1")
    assert mira is not None and (mira.bulk_favorites, mira.play_count) == (1, 1)
    assert world.calls == []


async def test_a_change_brings_the_profile_forward(world: World) -> None:
    world.logs.played("u1", "Tempo", [("s1", NOW)], "scrobble")
    await world.logs.flush()
    await world.profiles.compute_due()
    status = await world.profiles.status("u1")
    assert status is not None and status.due_at == NOW + DAY
    world.profiles.soon("u1")
    await world.profiles.compute_due()
    status = await world.profiles.status("u1")
    assert status is not None and status.due_at == NOW + 120
    world.now += 121
    computed = world.profiles.computed
    await world.profiles.compute_due()
    assert world.profiles.computed == computed + 1


async def test_steered_affinity_boosts_turns_off_and_leaves_hidden_out(world: World) -> None:
    for ident, name in (("a1", "Mira Quill"), ("a2", "Tobin Vale"), ("a3", "Ines Marrow")):
        await world.store.execute(
            "INSERT INTO taste_artists (owner_id, artist_id, name, affinity)"
            " VALUES ('u1', ?, ?, 2)",
            [ident, name],
        )
    await world.steering.steer("u1", "boost", "artist", "a1", source="dashboard")
    await world.steering.steer("u1", "turn_off", "artist", "a2", source="dashboard")
    await world.steering.steer("u1", "hide", "artist", "a3", source="dashboard")
    steered = await world.profiles.steered("u1")
    assert [(a.artist_id, value) for a, value in steered] == [("a1", 3.0), ("a2", 0.5)]
    # Boost counts the affinity as at least 2.0: an artist at 0.4, and one without any
    # evidence yet (a Tune choice), both come out at 3.0.
    await world.store.execute(
        "INSERT INTO taste_artists (owner_id, artist_id, name, affinity)"
        " VALUES ('u1', 'a4', 'Halden Row', 0.4)"
    )
    await world.steering.steer("u1", "boost", "artist", "a4", source="dashboard")
    await world.steering.steer("u1", "boost", "artist", "a9", source="agent", name="Orrin Pike")
    steered = await world.profiles.steered("u1")
    values = {a.artist_id: value for a, value in steered}
    assert values == {"a1": 3.0, "a4": 3.0, "a9": 3.0, "a2": 0.5}
    assert next(a.name for a, _ in steered if a.artist_id == "a9") == "Orrin Pike"


async def test_skips_count_against_an_artist_once_a_day_and_never_for_liked_songs(
    world: World,
) -> None:
    for song in ("s1", "s2", "s3", "s4", "s5", "s6"):
        await world.song(song, "al1", [("a1", "Mira Quill")])
    world.logs.played("u1", "Tempo", [("s2", NOW - 3 * DAY)], "scrobble")  # played before
    world.logs.rated("u1", "s3", 4)  # rated well
    await world.logs.flush()
    await world.store.execute("INSERT INTO collection_favorites VALUES ('u1', '1', 'song', 's4')")
    skip = "INSERT INTO taste_skips VALUES ('u1', 'Tempo', ?, ?, ?, 5, 0, 'unplayed')"
    for at, song, kind in (
        (NOW - 60, "s1", "definite"),  # counts
        (NOW - 50, "s5", "definite"),  # the same artist, the same day: not again
        (NOW - 40, "s2", "definite"),
        (NOW - 30, "s3", "definite"),
        (NOW - 20, "s4", "definite"),
        (NOW - DAY - 10, "s6", "probable"),  # logged, counts nothing for now
    ):
        await world.store.execute(skip, [at, song, kind])
    world.refused = True
    artists = await world.profiles.compute("u1", None, state="sign_in")
    assert artists["a1"].skips == pytest.approx(0.5 ** (60 / DAY / 90))
    assert "often skipped" not in artists["a1"].reason
    # A second day's skip counts too.
    await world.store.execute(skip, [NOW - DAY - 20, "s5", "definite"])
    artists = await world.profiles.compute("u1", None, state="sign_in")
    assert artists["a1"].skips == pytest.approx(
        0.5 ** (60 / DAY / 90) + 0.5 ** ((DAY + 20) / DAY / 90)
    )


async def test_a_radio_song_is_kept_once_a_day_and_exposed_once_started(world: World) -> None:
    radio = [Exposure("s1", {"position": 0}), Exposure("s2", {"position": 1})]
    world.logs.exposed("u1", "radio", "seed", radio)
    world.logs.exposed("u1", "radio", "seed", radio)  # asked again: nothing more
    world.logs.exposed("u1", "radio", "other", radio[:1])  # another seed: its own
    await world.logs.flush()
    # A restart forgets what was recorded today; the database keeps it once all the same.
    again = TasteLogs(world.store, "1", clock=lambda: world.now)
    again.exposed("u1", "radio", "seed", radio)
    await again.flush()
    rows = await world.store.fetchall(
        "SELECT run, song_id, day, started_at FROM taste_exposures ORDER BY run, song_id"
    )
    assert [tuple(r) for r in rows] == [
        ("other", "s1", "2031-05-20", None),
        ("seed", "s1", "2031-05-20", None),
        ("seed", "s2", "2031-05-20", None),
    ]
    # The next day, the same radio is recorded again.
    world.now = NOW + DAY
    world.logs.exposed("u1", "radio", "seed", radio[:1])
    # Started an hour later: that radio's song is exposed; the day before's, more than a
    # day earlier, stay as they were, and so does another account's song.
    world.now = NOW + DAY + 3600
    world.logs.now_playing("u1", "Tempo", "s1", None)
    world.logs.now_playing("u2", "Tempo", "s2", None)  # another account's
    await world.logs.flush()
    started = await world.store.fetchall(
        "SELECT run, song_id, day, started_at FROM taste_exposures WHERE started_at IS NOT NULL"
        " ORDER BY day, run"
    )
    assert [tuple(r) for r in started] == [("seed", "s1", "2031-05-21", NOW + DAY + 3600)]
    # A song reported as playing before the radio had it is not exposed by that report.
    world.logs.now_playing("u1", "Tempo", "s3", None)
    world.now += 60
    world.logs.exposed("u1", "radio", "seed", [Exposure("s3", {"position": 1})])
    await world.logs.flush()
    row = await world.store.fetchone("SELECT started_at FROM taste_exposures WHERE song_id='s3'")
    assert row is not None and row[0] is None
    # Published songs are kept each time, and only radio rows wait for a start.
    world.logs.exposed("u1", "agent", "run", radio[:1])
    world.logs.exposed("u1", "agent", "run", radio[:1])
    await world.logs.flush()
    agent = await world.store.fetchall("SELECT day FROM taste_exposures WHERE source='agent'")
    assert [r[0] for r in agent] == ["", ""]


async def test_the_play_log_says_how_far_back_it_reaches(world: World) -> None:
    assert await world.profiles.log_days("u1") == 0.0
    world.logs.played("u1", "Tempo", [("s1", NOW - 10 * DAY), ("s2", NOW)], "scrobble")
    await world.logs.flush()
    assert await world.profiles.log_days("u1") == pytest.approx(10.0)


# --- a release's role and score --------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "credit", "title", "expected"),
    [
        ("Mira Quill", "Mira Quill", "Harbor Lights", "lead"),
        ("Kali Fen", "Kali Fen & Orrin Pike", "Devour", "first"),
        ("Orrin Pike", "Kali Fen & Orrin Pike", "Devour", "co"),
        ("Orrin Pike", "Kali Fen feat. Orrin Pike", "Devour", "featured"),
        ("Orrin Pike", "Kali Fen", "Devour (feat. Orrin Pike)", "featured"),
        ("Orrin Pike", "Kali Fen", "Devour (with Orrin Pike)", "featured"),
        ("Salt, Ash & Ember", "Salt, Ash & Ember", "Tide", "lead"),
        ("Orrin Pike", "Kali Fen", "Devour", "unclear"),
    ],
)
def test_the_role_comes_from_the_credit_and_title(
    name: str, credit: str, title: str, expected: str
) -> None:
    assert role(name, credit, title) == expected


def test_scores_fade_with_age_and_repeats_count_less() -> None:
    today = date(2031, 5, 20)
    assert freshness(today, today, 30) == 1.0
    assert freshness(date(2031, 4, 20), today, 30) == pytest.approx(0.6)
    assert freshness(date(2031, 6, 1), today, 30) == 1.0  # announced
    days = {"r1": today, "r2": date(2031, 5, 5), "r3": today, "r4": today}
    ranked = rank(
        [
            candidate("r1", "a1", "Mira Quill", "Mira Quill", "One", 4.0, "why"),
            candidate("r2", "a1", "Mira Quill", "Mira Quill", "Two", 4.0, "why"),
            candidate("r3", "a1", "Mira Quill", "Halden Row feat. Mira Quill", "Three", 4.0, ""),
            # r3 also through Halden, who leads it: the better of the two.
            candidate("r3", "a2", "Halden Row", "Halden Row feat. Mira Quill", "Three", 2.0, "w"),
            candidate("r4", "a3", "Ines Marrow", "Ines Marrow", "Four", 1.0, "w"),
        ],
        days,
        today,
        30,
    )
    assert [(r.ref, r.artist_id, r.score) for r in ranked] == [
        ("r1", "a1", 4.0),
        ("r2", "a1", pytest.approx(4.0 * 0.8 * 0.8)),
        ("r3", "a2", 2.0),
        ("r4", "a3", 1.0),
    ]
    assert ranked[0].reason == "why, leads it"
    assert candidate("r", "a", "N", "N", "T", 1.0, "").reason == "Leads it"
    # A version of another release counts 0.6.
    piano = candidate("r", "a", "N", "N", "Harbor Lights (Piano Version)", 2.0, "why")
    assert piano.base == pytest.approx(1.2)
    assert piano.reason == "why, leads it, a version of another release"


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Harbor Lights (Piano Version)", True),
        ("Harbor Lights - Sped Up", True),
        ("Harbor Lights (Slowed + Reverb)", True),
        ("Low Glow [Remixes]", True),
        ("Low Glow (Live at the Pier)", True),
        ("Low Glow (Acoustic) [feat. Orrin Pike]", True),
        ("Low Glow (Radio Edit)", True),
        ("Low Glow (2031 Remaster)", True),
        ("Low Glow (Original Mix)", False),
        ("Low Glow (Deluxe Edition)", False),
        ("Low Glow (feat. Live Wire)", False),  # a credit, not a version
        ("Live Forever", False),
        ("Harbor Lights", False),
    ],
)
def test_a_version_is_named_in_the_title_s_brackets_or_dash_suffix(
    title: str, expected: bool
) -> None:
    assert is_version(title) is expected


# --- removal with the account --------------------------------------------------------------


async def test_the_hourly_sweep_removes_a_removed_accounts_taste(world: World) -> None:
    world.logs.played("gone", "Tempo", [("s1", NOW)], "scrobble")
    world.logs.played("kept", "Tempo", [("s1", NOW)], "scrobble")
    world.logs.exposed("gone", "radio", "x", [Exposure("s1", {})])
    await world.logs.flush()
    await world.steering.steer("gone", "hide", "artist", "a1", source="app")
    await world.store.execute(
        "INSERT INTO new_release_follows VALUES ('gone', 'a1', 'Mira Quill', 'always', 'app', 0)"
    )
    assert await world.taste.owners() == {"gone", "kept"}
    reasons = Reasons(world.store, "1", None, lambda work: None)  # type: ignore[arg-type, return-value]
    reasons.forgetters.append(world.taste)

    async def removed(owner: str) -> bool:
        if owner == "kept":
            raise RuntimeError("no answer")  # stays, until Navidrome answers
        return owner == "gone"

    assert await reasons.forget_once(removed) == 1
    assert await world.taste.owners() == {"kept"}
    assert not world.steering.hidden_now("gone")


# --- review fixes ------------------------------------------------------------------------


def _call(name: str, query: str, headers: list[tuple[bytes, bytes]] | None = None) -> RestCall:
    return RestCall.build(
        name, "GET", f"/rest/{name}".encode(), query.encode(), headers or [], None
    )


class _Heard:
    """What the now-playing log is told."""

    def __init__(self) -> None:
        self.reports: list[tuple[Any, ...]] = []

    def now_playing(
        self, owner: str, app: str, song: str, position: float | None, **kw: Any
    ) -> None:
        self.reports.append((song, position, kw["device"], kw["shown"]))


def _now_playing(asked: RestCall, call: RestCall | None = None) -> list[tuple[Any, ...]]:
    heard = _Heard()
    CollectionRequests._now_playing(None, heard, "u1", asked, call or asked)  # type: ignore[arg-type]
    return heard.reports


def test_each_submission_of_a_batch_is_a_play_even_the_same_song_twice() -> None:
    t1, t2 = int((NOW - 600) * 1000), int((NOW - 300) * 1000)
    call = _call("scrobble", f"id=s1&time={t1}&id=s2&time={t1}&id=s1&time={t2}&id=s1&time={t2}")
    assert _submissions(call, NOW) == [("s1", NOW - 600), ("s2", NOW - 600), ("s1", NOW - 300)]
    # (Collection attribution still takes one time per song.)
    assert set(_play_times(call, NOW)) == {"s1", "s2"}


async def test_the_play_log_keeps_both_plays_of_one_song(world: World) -> None:
    world.logs.played("u1", "Tempo", [("s1", NOW - 600), ("s1", NOW - 300)], "scrobble")
    await world.logs.flush()
    rows = await world.store.fetchall("SELECT played_at FROM taste_plays ORDER BY played_at")
    assert [r[0] for r in rows] == [NOW - 600, NOW - 300]


def test_now_playing_is_logged_as_navidrome_takes_it() -> None:
    device = [(b"x-nd-client-unique-id", b"phone-1")]
    # A "now playing" scrobble: its first ID, its position, the app's instance.
    asked = _call("scrobble", "id=sh.tr.demo.1&id=s9&submission=false&position=42", device)
    forwarded = _call("scrobble", "id=n1&id=s9&submission=false&position=42", device)
    assert _now_playing(asked, forwarded) == [("n1", 42.0, "phone-1", "sh.tr.demo.1")]
    assert _now_playing(_call("scrobble", "id=s1&submission=false&position=x")) == [
        ("s1", 0.0, "", "s1")
    ]
    cookie = [(b"cookie", b"a=b; X-ND-Client-Unique-Id=tab-7")]
    assert _now_playing(_call("scrobble", "id=s1&submission=false", cookie)) == [
        ("s1", None, "tab-7", "s1")
    ]
    # reportPlayback: only what Navidrome would accept, starting or playing a song.
    good = "mediaId=s1&mediaType=song&positionMs=5000&state=playing"
    assert _now_playing(_call("reportPlayback", good)) == [("s1", 5.0, "", "s1")]
    for bad in (
        "mediaId=s1&mediaType=song&positionMs=-1&state=playing",
        "mediaId=s1&mediaType=song&state=playing",
        "mediaId=s1&positionMs=0&state=playing",
        "mediaId=s1&mediaType=song&positionMs=0&state=dancing",
        good + "&playbackRate=0",
        good + "&playbackRate=nan",
        "mediaId=s1&mediaType=song&positionMs=0&state=paused",
        "mediaId=s1&mediaType=podcast&positionMs=0&state=playing",
    ):
        assert _now_playing(_call("reportPlayback", bad)) == [], bad
    assert _playback_valid(_call("reportPlayback", good + "&playbackRate=1.5"))


async def test_a_radio_catalog_song_is_one_song_from_radio_to_play(world: World) -> None:
    natives = {"sh.tr.demo.1": "n1"}

    async def native(ident: str) -> str | None:
        return natives.get(ident)

    world.logs.native = native
    radio = [Exposure("sh.tr.demo.1", {}), Exposure("sh.tr.demo.2", {})]
    world.logs.exposed("u1", "radio", "seed", radio)
    await world.logs.flush()
    query = "SELECT song_id, catalog_id, started_at FROM taste_exposures ORDER BY catalog_id"
    rows = await world.store.fetchall(query)
    assert [tuple(r) for r in rows] == [
        ("n1", "sh.tr.demo.1", None),  # in the library: its native ID
        ("sh.tr.demo.2", "sh.tr.demo.2", None),  # not yet
    ]
    # The second is added to the library; asked again the same day (after a restart), each
    # stays once.
    natives["sh.tr.demo.2"] = "n2"
    again = TasteLogs(world.store, "1", clock=lambda: world.now)
    again.native = native
    again.exposed("u1", "radio", "seed", radio)
    await again.flush()
    assert len(await world.store.fetchall(query)) == 2
    # Played: Navidrome got the native ID, the app sent the catalog one (or the native).
    world.now += 60
    world.logs.now_playing("u1", "Tempo", "n2", None, shown="sh.tr.demo.2")
    world.logs.now_playing("u1", "Tempo", "n1", None)
    await world.logs.flush()
    rows = await world.store.fetchall(query)
    assert [tuple(r) for r in rows] == [
        ("n1", "sh.tr.demo.1", NOW + 60),
        ("n2", "sh.tr.demo.2", NOW + 60),
    ]


def test_two_devices_of_one_app_without_an_instance_id_give_no_skip() -> None:
    lengths = {"a": 200.0, "b": 200.0, "c": 200.0}
    # A phone plays a, a tablet starts b, the phone reports a again: ambiguous, no skip.
    shared = [
        ("u1", "Tempo", 0.0, "a", None),
        ("u1", "Tempo", 10.0, "b", None),
        ("u1", "Tempo", 30.0, "a", None),
    ]
    assert find_skips(shared, {}, lengths, until=1000.0) == []
    # With their instance IDs, each device is its own: a was heard on, nothing skipped,
    # and the phone's later change from a to c is a skip of a.
    told = [
        ("u1", "Tempo\x1fphone", 0.0, "a", None),
        ("u1", "Tempo\x1fphone", 30.0, "a", None),
        ("u1", "Tempo\x1fphone", 40.0, "c", None),
        ("u1", "Tempo\x1ftablet", 10.0, "b", None),
    ]
    skips = find_skips(told, {}, lengths, until=1000.0)
    assert [(s.app, s.song_id, s.listened) for s in skips] == [("Tempo", "a", 40.0)]


async def test_skips_are_told_apart_by_the_apps_instance(world: World) -> None:
    for song in ("s1", "s2", "s3"):
        await world.song(song, "al", [("a1", "Mira Quill")])
    for at, song, device in (
        (-3600, "s1", "phone"),
        (-3590, "s2", "tablet"),
        (-3580, "s3", "phone"),
    ):
        world.now = NOW + at
        world.logs.now_playing("u1", "Tempo", song, None, device=device)
    await world.logs.flush()
    world.now = NOW
    assert await world.logs.derive_skips() == 1  # the phone's s1; the tablet's s2 goes on
    rows = await world.store.fetchall("SELECT app, song_id, history FROM taste_skips")
    assert [tuple(r) for r in rows] == [("Tempo", "s1", "unknown")]


async def test_a_skip_counts_only_once_navidrome_says_the_song_was_never_played(
    world: World,
) -> None:
    for song in ("s1", "s2", "s3", "s4"):
        await world.song(song, f"al{song}", [(f"a{song}", f"Artist {song}")])
    skip = "INSERT INTO taste_skips VALUES ('u1', 'Tempo', ?, ?, 'definite', 5, 0, 'unknown')"
    for at, song in ((NOW - 400, "s1"), (NOW - 300, "s2"), (NOW - 200, "s3"), (NOW - 100, "s4")):
        await world.store.execute(skip, [at, song])
    # s1 was played once, after the skip (the log has it): never before. s2 was played
    # before Shijhon's log began (an upgrade): played. s3 cannot be read now. s4 is gone.
    world.logs.played("u1", "Tempo", [("s1", NOW - 50)], "scrobble")
    await world.logs.flush()
    world.answers["song.s1"] = {"id": "s1", "playCount": 1}
    world.answers["song.s2"] = {"id": "s2", "playCount": 3}
    world.answers["song.s3"] = {"id": "s3", "playCount": 0}
    # Without a sign-in nothing is known: the skips are kept and count nothing.
    world.refused = True
    await world.profiles.compute("u1", None, state="sign_in")
    assert not any(a.skips for a in (await world.profiles.artists("u1")))
    world.refused = False
    reads = 0
    real = world.account

    async def counting(owner: str) -> Read:
        read = await real(owner)

        async def wrapped(method: str, params: Sequence[tuple[str, str]]) -> dict[str, Any]:
            nonlocal reads
            if method == "getSong" and dict(params)["id"] == "s3":
                reads += 1
                raise Unavailable
            return await read(method, params)

        return wrapped

    await world.profiles.compute("u1", await counting("u1"))
    rows = await world.store.fetchall("SELECT song_id, history FROM taste_skips ORDER BY song_id")
    histories = {str(r[0]): str(r[1]) for r in rows}
    # s3's read failed and stopped the pass; the newest come first, so s4 was read.
    assert histories == {"s1": "unknown", "s2": "unknown", "s3": "unknown", "s4": "played"}
    await world.profiles.compute("u1", await real("u1"))
    rows = await world.store.fetchall("SELECT song_id, history FROM taste_skips ORDER BY song_id")
    assert {str(r[0]): str(r[1]) for r in rows} == {
        "s1": "unplayed",
        "s2": "played",
        "s3": "unplayed",
        "s4": "played",
    }
    artists = {a.artist_id: a.skips for a in await world.profiles.artists("u1")}
    assert artists["as1"] > 0 and artists["as3"] > 0
    assert not artists.get("as2") and not artists.get("as4")


async def test_a_ratings_read_keeps_what_an_app_changed_and_what_it_did_not_cover(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    for n in range(3):
        await world.song(f"s{n}", "al", [("a1", "Mira Quill")])
    # Kept: s0 rated 2 (stale), s1 rated by an app after the read began, s2 cleared by an
    # app after it began.
    rows = [("s0", 2, 0.0), ("s1", 5, NOW + 1), ("s2", 0, NOW + 1)]
    for item, rating, changed in rows:
        await world.store.execute(
            "INSERT INTO taste_ratings (owner_id, kind, item_id, rating, first_seen, changed_at)"
            " VALUES ('u1', 'song', ?, ?, 0, ?)",
            [item, rating, changed],
        )
    world.answers["songs"] = [{"id": "s1"}, {"id": "s2", "userRating": 4}, {"id": "s0"}]
    await world.profiles.compute("u1", await world.account("u1"))
    kept = await world.store.fetchall("SELECT item_id, rating FROM taste_ratings ORDER BY item_id")
    assert [tuple(r) for r in kept] == [("s1", 5), ("s2", 0)]
    # A read that stops at its page limit covers only what it saw.
    monkeypatch.setattr(profile, "RATINGS_PAGES", 1)
    monkeypatch.setattr(profile, "PAGE", 2)
    await world.store.execute(
        "INSERT INTO taste_ratings (owner_id, kind, item_id, rating, first_seen)"
        " VALUES ('u1', 'song', 'far', 3, 0), ('u1', 'song', 's0', 2, 0)"
    )
    await world.store.execute("UPDATE taste_profiles SET ratings_at = NULL")
    world.answers["songs"] = [{"id": "s0"}, {"id": "s9", "userRating": 1}]
    world.now += 10
    await world.profiles.compute("u1", await world.account("u1"))
    kept = await world.store.fetchall("SELECT item_id, rating FROM taste_ratings ORDER BY item_id")
    assert [tuple(r) for r in kept] == [("far", 3), ("s1", 5), ("s2", 0), ("s9", 1)]


async def test_a_failed_ratings_read_keeps_the_last_and_is_tried_again_soon(
    world: World,
) -> None:
    await world.song("s1", "al", [("a1", "Mira Quill")])
    world.logs.rated("u1", "s1", 4)
    await world.logs.flush()
    # An empty library's artists answer "not found": the read goes on.
    world.failing["getArtists"] = NotFound()
    world.failing["search3"] = Unavailable()
    await world.profiles.compute("u1", await world.account("u1"))
    status = await world.profiles.status("u1")
    assert status is not None and status.ratings_at is None and status.state == ""
    assert status.due_at == pytest.approx(NOW + RETRY_SECONDS)
    kept = await world.store.fetchall("SELECT item_id, rating FROM taste_ratings")
    assert [tuple(r) for r in kept] == [("s1", 4)]
    del world.failing["search3"]
    world.answers["songs"] = [{"id": "s1", "userRating": 4}]
    world.now += RETRY_SECONDS
    await world.profiles.compute("u1", await world.account("u1"))
    status = await world.profiles.status("u1")
    assert status is not None and status.ratings_at == world.now


def test_only_a_refused_sign_in_means_not_signed_in() -> None:
    refused = account_error(SignInRefused())
    assert isinstance(refused, NotSignedIn)
    assert isinstance(account_error(PlaylistError("rejected")), NotSignedIn)
    assert isinstance(account_error(ErrorAnswer("x", 70)), NotFound)
    for other in (ErrorAnswer("x", 0), ErrorAnswer("x", None), UpstreamUnavailable("down")):
        found = account_error(other)
        assert isinstance(found, Unavailable) and not isinstance(found, NotFound)


async def test_undoing_earlier_ratings_takes_back_only_earlier_one_stars(world: World) -> None:
    for song, artist in (("s1", "a1"), ("s2", "a2"), ("s3", "a3")):
        await world.song(song, f"al{song}", [(artist, f"Artist {artist}")])
    world.answers["songs"] = [
        {"id": "s1", "userRating": 1},
        {"id": "s2", "userRating": 5},
        {"id": "s3", "userRating": 1},
    ]
    await world.profiles.compute("u1", await world.account("u1"))
    await world.steering.set_earlier_ratings("u1", False, source="dashboard")
    # An app gives s3 one star again: a new rating, counted.
    world.now += 60
    world.logs.rated("u1", "s3", 1)
    await world.logs.flush()
    artists = await world.profiles.compute("u1", None, state="sign_in")
    assert "a1" not in artists or artists["a1"].rating == 0  # an earlier one-star: taken back
    assert artists["a2"].rating == 1.0  # five stars from before still count
    assert artists["a3"].rating == -1.0
    hidden = world.steering.hidden_now("u1")
    assert hidden.songs == {"s3"}


async def test_plays_beyond_the_log_are_dated_no_later_than_its_start(world: World) -> None:
    await world.song("s1", "al1", [("a1", "Mira Quill")])
    world.logs.played("u1", "Tempo", [("s1", NOW - 10 * DAY)], "scrobble")
    await world.logs.flush()
    world.answers["albums.recent"] = [
        # 5 plays, 1 of them logged; last played today: the other 4 at the log's start.
        {"id": "al1", "artistId": "a1", "artist": "Mira Quill", "playCount": 5, "played": iso(0)},
        # Last played before the log began: then.
        {"id": "al2", "artistId": "a2", "artist": "Tobin Vale", "playCount": 2, "played": iso(40)},
    ]
    artists = await world.profiles.compute("u1", await world.account("u1"))
    fade = 0.5 ** (10 / 90)
    assert artists["a1"].plays == pytest.approx(5 * fade)
    assert artists["a1"].last_played == pytest.approx(NOW - 10 * DAY)
    assert artists["a2"].plays == pytest.approx(2 * 0.5 ** (40 / 90))


async def test_writes_that_fail_wait_again_and_a_stop_writes_what_waits(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.logs.played("u1", "Tempo", [("s1", NOW)], "scrobble")
    real = world.logs._write
    failing = True

    async def write(taken: list[tuple[str, tuple[Any, ...]]]) -> int:
        if failing:
            raise RuntimeError("disk")
        return await real(taken)

    monkeypatch.setattr(world.logs, "_write", write)
    with pytest.raises(RuntimeError):
        await world.logs.flush()
    world.logs.played("u1", "Tempo", [("s2", NOW + 1)], "scrobble")
    failing = False
    stopping = True
    world.logs.stopping = lambda: stopping
    await world.logs.run()  # stopped at once: what waits is written once more
    rows = await world.store.fetchall("SELECT song_id FROM taste_plays ORDER BY played_at")
    assert [r[0] for r in rows] == ["s1", "s2"]
    assert world.logs.dropped == 0
    # A batch that cannot wait again for lack of room is counted as dropped.
    monkeypatch.setattr(logs, "QUEUE_LIMIT", 2)
    world.logs.played("u1", "Tempo", [("s3", NOW), ("s4", NOW)], "scrobble")
    failing = True
    with pytest.raises(RuntimeError):
        await world.logs.flush()
    assert world.logs.dropped == 0
    world.logs._waiting.appendleft(("play", ("u1", NOW, "s5", "Tempo", "scrobble")))
    with pytest.raises(RuntimeError):
        await world.logs.flush()
    assert world.logs.dropped == 1


async def test_the_sweep_then_a_due_pass_leaves_nothing_of_a_removed_account(
    world: World,
) -> None:
    await world.store.execute(
        "INSERT INTO new_release_accounts (owner_id, username, enabled_at) VALUES ('gone', 'g', 0)"
    )
    await world.store.execute(
        "INSERT INTO new_release_artists (owner_id, artist_id, name) VALUES ('gone', 'a1', 'M')"
    )
    world.logs.played("gone", "Tempo", [("s1", NOW)], "scrobble")
    await world.logs.flush()
    world.logs.played("gone", "Tempo", [("s2", NOW)], "scrobble")  # still waiting
    world.logs.played("kept", "Tempo", [("s2", NOW)], "scrobble")
    told: list[str] = []
    world.taste.removed = told.append
    reasons = Reasons(world.store, "1", None, lambda work: None)  # type: ignore[arg-type, return-value]
    reasons.forgetters.append(world.taste)

    async def removed(owner: str) -> bool:
        return owner == "gone"

    assert await world.taste.owners() == {"gone"}
    assert await reasons.forget_once(removed) == 1
    assert told == ["gone"]
    world.profiles.soon("gone")
    world.logs.played("gone", "Tempo", [("s3", NOW)], "scrobble")  # (a late report)
    await world.logs.flush()
    await world.profiles.compute_due()
    for table in ("taste_plays", "taste_profiles", "new_release_accounts", "new_release_artists"):
        rows = await world.store.fetchall(f"SELECT DISTINCT owner_id FROM {table}")  # noqa: S608
        assert "gone" not in {r[0] for r in rows}, table
    assert {r[0] for r in await world.store.fetchall("SELECT owner_id FROM taste_plays")} == {
        "kept"
    }
    # A profile computed meanwhile writes nothing.
    await world.profiles.compute("gone", None, state="sign_in")
    assert await world.profiles.status("gone") is None

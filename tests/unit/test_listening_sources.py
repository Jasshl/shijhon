"""Where an account's listening history, similar songs and tags come from (its choices on
the Playlists page): Navidrome's own plays and similar songs, ListenBrainz's listens and
similar songs, MusicBrainz's tags through ListenBrainz, and Last.fm for a key it accepts.
With invented music, stand-ins for ListenBrainz and Last.fm, and a scripted Navidrome."""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from pydantic import SecretStr

from shijhon.config import ListenBrainzSettings
from shijhon.playlists import listenbrainz as listenbrainz_module
from shijhon.playlists import navidrome as navidrome_module
from shijhon.playlists.facts import TAG_TTL, Facts, tag_key
from shijhon.playlists.listenbrainz import ListenBrainz
from shijhon.playlists.model import Connection, PlaylistError, Track
from shijhon.playlists.prompt import context
from shijhon.playlists.service import Playlists
from shijhon.store.db import apply_migrations, load_migrations
from tests.harness.fake_lastfm import KEY, FakeLastFm
from tests.harness.fake_listenbrainz import FakeListenBrainz
from tests.unit.test_playlist_requests import connected, service_at

pytestmark = pytest.mark.anyio
DAY = 86400


def iso(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).isoformat().replace("+00:00", "Z")


class Navidrome:
    """A scripted Navidrome as one account sees it: albums it played, their songs' play
    counts and last plays, a search, and its own similar songs."""

    def __init__(self) -> None:
        self.albums: dict[str, list[dict[str, Any]]] = {}  # album -> songs
        self.similar: dict[str, list[dict[str, Any]]] = {}  # song ID -> similar songs
        self.related: dict[str, list[dict[str, Any]]] = {}
        self.artists: list[dict[str, str]] = []
        self.calls: list[tuple[str, dict[str, str]]] = []

    def play(self, album: str, ident: str, artist: str, title: str, plays: int, at: float) -> None:
        self.albums.setdefault(album, []).append(
            {
                "id": ident,
                "artist": artist,
                "title": title,
                "album": album,
                "duration": 200,
                "playCount": plays,
                "played": iso(at),
            }
        )

    def songs(self) -> list[dict[str, Any]]:
        return [song for songs in self.albums.values() for song in songs]

    async def __call__(self, connection: Any, method: str, params: Any = ()) -> dict[str, Any]:
        asked = dict(params)
        self.calls.append((method, asked))
        if method == "getAlbumList2":
            listed = sorted(
                (
                    {
                        "id": album,
                        "played": max(s["played"] for s in songs),
                        "playCount": sum(s["playCount"] for s in songs),
                    }
                    for album, songs in self.albums.items()
                ),
                key=lambda a: a["played"],
                reverse=True,
            )
            start = int(asked.get("offset", "0"))
            return {"albumList2": {"album": listed[start : start + int(asked["size"])]}}
        if method == "getAlbum":
            return {"album": {"id": asked["id"], "song": self.albums[asked["id"]]}}
        if method == "search3":
            if asked.get("artistCount") == "10":
                return {"searchResult3": {"artist": self.artists}}
            words = asked["query"].casefold().split()
            found = [
                s
                for s in self.songs() + [x for xs in self.similar.values() for x in xs]
                if all(w in f"{s['artist']} {s['title']}".casefold() for w in words)
            ]
            return {"searchResult3": {"song": found}}
        if method == "getSimilarSongs2":
            return {"similarSongs2": {"song": self.similar.get(asked["id"], [])}}
        if method == "getArtistInfo2":
            return {"artistInfo2": {"similarArtist": self.related.get(asked["id"], [])}}
        raise AssertionError(method)


def listening(service: Playlists, fake: FakeListenBrainz, **settings: Any) -> ListenBrainz:
    found = ListenBrainz(ListenBrainzSettings(**settings), transport=fake.transport())
    service.history.listenbrainz = found
    return found


async def choose(service: Playlists, **choices: Any) -> Connection:
    connection = (await service.connection("owner")).model_copy(update=choices)
    await service.repo.connect(connection)
    return await service.connection("owner")


# --- the choices -------------------------------------------------------------------------


def test_the_defaults_are_free_and_a_key_in_use_keeps_last_fm() -> None:
    plain = connected()
    assert (plain.listens_source, plain.similar_source, plain.tags_source) == (
        "shijhon",
        "listenbrainz",
        "musicbrainz",
    )
    plain.require_history()  # The local play log needs no connection
    # A connection saved before the choices existed keeps Last.fm where its key served.
    saved = json.loads(connected(history_user="listener", history_key=SecretStr(KEY)).stored())
    for name in ("listens_source", "similar_source", "tags_source"):
        saved.pop(name)
    old = Connection.model_validate(saved)
    assert (old.listens_source, old.similar_source, old.tags_source) == ("lastfm",) * 3
    # A key without a username served radio and tags, not history.
    keyed = Connection.model_validate({**saved, "history_user": ""})
    assert keyed.listens_source == "shijhon" and keyed.similar_source == "lastfm"
    # A choice that is saved stays as it is.
    chosen = connected(history_key=SecretStr(KEY), similar_source="navidrome", tags_source="none")
    again = Connection.model_validate_json(chosen.stored())
    assert (again.similar_source, again.tags_source) == ("navidrome", "none")


def test_each_history_source_says_what_it_needs() -> None:
    with pytest.raises(PlaylistError, match="ListenBrainz username"):
        connected(listens_source="listenbrainz").require_history()
    with pytest.raises(PlaylistError, match=r"Last\.fm username"):
        connected(listens_source="lastfm", history_key=SecretStr(KEY)).require_history()
    connected(listens_source="listenbrainz", listenbrainz_user="night-owl").require_history()
    for name in ("a/b", "..", "line\nbreak"):
        with pytest.raises(ValueError):
            connected(listenbrainz_user=name)


async def test_choices_are_saved_and_a_new_history_source_forgets_imported_listens(
    tmp_path: Path,
) -> None:
    async with service_at(tmp_path / "db", ai=False) as service:
        chosen = await choose(
            service,
            listens_source="listenbrainz",
            listenbrainz_user="night-owl",
            similar_source="navidrome",
            tags_source="none",
        )
        assert (chosen.listens_source, chosen.listenbrainz_user) == ("listenbrainz", "night-owl")
        assert (chosen.similar_source, chosen.tags_source) == ("navidrome", "none")
        store = service.repo.store
        await store.execute(
            "INSERT INTO playlist_listens VALUES ('owner', 1, 'Ana Brandt', 'Boats', '')"
        )
        await store.execute("UPDATE playlist_owners SET history_until=5, history_from=1")
        # Similar songs and tags change nothing imported.
        await choose(service, similar_source="listenbrainz", tags_source="musicbrainz")
        assert (await store.fetchone("SELECT count(*) FROM playlist_listens"))[0] == 1
        # Another history source (or user) starts again.
        await choose(service, listens_source="navidrome")
        assert (await store.fetchone("SELECT count(*) FROM playlist_listens"))[0] == 0
        row = await store.fetchone("SELECT history_until, history_from FROM playlist_owners")
        assert tuple(row) == (0, 0)


# --- listening history -------------------------------------------------------------------


async def test_imported_history_reads_the_last_commit_without_the_writer(tmp_path: Path) -> None:
    async with service_at(tmp_path / "db", ai=False) as service:
        connection = await choose(
            service, listens_source="listenbrainz", listenbrainz_user="night-owl"
        )
        store = service.repo.store
        await store.execute(
            "INSERT INTO playlist_listens VALUES ('owner',1,'Ana Brandt','Boats','')"
        )
        async with store.transaction() as writer:
            await writer.execute("DELETE FROM playlist_listens")
            with anyio.fail_after(2):
                plays = await service.history.local_plays(connection)
            assert [play["title"] for play in plays] == ["Boats"]
        assert await service.history.local_plays(connection) == []


async def test_navidrome_s_plays_are_the_history_and_are_not_saved(tmp_path: Path) -> None:
    async with service_at(tmp_path / "db", ai=False) as service:
        now = time.time()
        navidrome = Navidrome()
        navidrome.play("Morning", "n1", "Cloud Orchard", "A Quiet Room", 7, now - 2 * DAY)
        navidrome.play("Morning", "n2", "Cloud Orchard", "Unplayed Lately", 3, now - 200 * DAY)
        navidrome.play("Harbor", "n3", "Ana Brandt", "Paper Boats", 2, now - 5 * DAY)
        navidrome.play("Old", "n4", "Ilse Marek", "Long Ago", 9, now - 300 * DAY)
        service.client.call = navidrome  # type: ignore[method-assign]
        connection = await choose(service, listens_source="navidrome")
        listens, first = await service.history.sync(connection)
        assert [(s["title"], s["plays"]) for s in listens] == [
            ("A Quiet Room", 7),
            ("Paper Boats", 2),
        ]
        assert first == pytest.approx(now - service.settings.history_days * DAY, abs=5)
        # The album played longest ago is not read: the list stops at the history's days.
        assert [p["id"] for m, p in navidrome.calls if m == "getAlbum"] == ["Morning", "Harbor"]
        store = service.repo.store
        assert (await store.fetchone("SELECT count(*) FROM playlist_listens"))[0] == 0
        assert listens.complete  # type: ignore[attr-defined]
        # What an agent reads counts the plays, said to be all-time plays of songs played
        # lately, not listens one by one.
        found = await context(service, connection, history=True, library=False)
        assert found["history"][0] == {
            "artist": "Cloud Orchard",
            "title": "A Quiet Room",
            "plays": 7,
        }
        assert found["history_source"] == "navidrome"
        assert found["history_format"] == "recently_played_songs_with_all_time_play_counts"
        assert found["history_complete"] is True


async def test_navidrome_s_plays_are_read_within_a_budget_and_say_when_cut_short(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(navidrome_module, "PLAYS_SECONDS", 0.6)
    monkeypatch.setattr(navidrome_module, "PLAYED_ALBUMS", 30)
    async with service_at(tmp_path / "db", ai=False) as service:
        now = time.time()
        navidrome = Navidrome()
        for number in range(60):  # newest first: album 0 was played last
            navidrome.play(
                f"A{number:02}",
                f"n{number}",
                "Cloud Orchard",
                f"Song {number}",
                1,
                now - DAY - number * 60,
            )
        plain = navidrome.__call__
        at_once = 0
        most = 0

        async def slow(connection: Any, method: str, params: Any = ()) -> dict[str, Any]:
            nonlocal at_once, most
            if method != "getAlbum":
                return await plain(connection, method, params)
            at_once += 1
            most = max(most, at_once)
            try:
                await anyio.sleep(0.1)
                return await plain(connection, method, params)
            finally:
                at_once -= 1

        service.client.call = slow  # type: ignore[method-assign]
        connection = await choose(service, listens_source="navidrome")
        started = time.monotonic()
        listens, _ = await service.history.sync(connection)
        assert time.monotonic() - started < 1.5
        assert not listens.complete  # type: ignore[attr-defined]
        read = [p["id"] for m, p in navidrome.calls if m == "getAlbum"]
        # At most PLAYED_ALBUMS albums, the most recently played, several at once.
        assert len(read) <= 30 and set(read) <= {f"A{n:02}" for n in range(30)}
        assert 1 < most <= navidrome_module.AT_ONCE
        assert listens and listens[0]["title"] == "Song 0"
        found = await context(service, connection, history=True, library=False)
        assert found["history_complete"] is False


async def test_listenbrainz_listens_are_imported_page_by_page_with_the_username_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(listenbrainz_module, "LISTENS_PAGE", 2)
    async with service_at(tmp_path / "db", ai=False) as service:
        now = int(time.time())
        fake = FakeListenBrainz()
        fake.listens["night owl"] = [
            (now - 100, "Cloud Orchard", "A Quiet Room", "Morning"),
            (now - 200, "Ana Brandt", "Paper Boats", "Harbor"),
            (now - 200, "Ana Brandt", "Tide Line", "Harbor"),  # (the same second)
            (now - 300, "Cloud Orchard", "A Quiet Room", "Morning"),
            (now - 400 * DAY, "Ilse Marek", "Long Ago", ""),  # before the history's days
        ]
        listening(service, fake)
        connection = await choose(
            service, listens_source="listenbrainz", listenbrainz_user="night owl"
        )
        listens, _ = await service.history.sync(connection)
        assert sorted((s["at"], s["title"]) for s in listens) == [
            (now - 300, "A Quiet Room"),
            (now - 200, "Paper Boats"),
            (now - 200, "Tide Line"),
            (now - 100, "A Quiet Room"),
        ]
        asked = fake.asked("/1/user/")
        assert len(asked) >= 2 and all(a.host == "api.listenbrainz.org" for a in asked)
        assert all("authorization" not in a.headers for a in asked)
        # The next import adds what is new.
        fake.listens["night owl"].append((now + 1, "Ana Brandt", "New One", "Harbor"))
        later = await service.history.sync(connection)
        assert len(later[0]) in (4, 5)  # (a listen in this very second may wait a run)


async def test_long_listens_are_asked_for_in_smaller_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(listenbrainz_module, "LISTENS_PAGE", 40)
    monkeypatch.setattr(listenbrainz_module, "FEWEST_LISTENS", 5)
    monkeypatch.setattr(listenbrainz_module, "BODY_LIMIT", 20_000)
    async with service_at(tmp_path / "db", ai=False) as service:
        now = int(time.time())
        fake = FakeListenBrainz()
        fake.listen_padding = 500
        fake.listens["night owl"] = [
            (now - 100 * (n + 1), "Cloud Orchard", f"Song {n}", "Morning") for n in range(50)
        ]
        found = listening(service, fake)
        connection = await choose(
            service, listens_source="listenbrainz", listenbrainz_user="night owl"
        )
        listens, _ = await service.history.sync(connection)
        assert len(listens) == 50
        counts = [a.params["count"] for a in fake.asked("/1/user/")]
        assert counts[:2] == ["40", "20"] and set(counts[2:]) == {"20"}
        assert found.available  # (a page too large rests nothing)


async def test_a_failed_history_import_does_not_rest_listenbrainz(tmp_path: Path) -> None:
    async with service_at(tmp_path / "db", ai=False) as service:
        fake = FakeListenBrainz()
        fake.listens["night owl"] = [(int(time.time()) - 100, "Ana Brandt", "Boats", "")]
        fake.listens_status = 503
        fake.song("Ana Brandt", "Boats", [("Birch", "Hollow")])
        found = listening(service, fake)
        connection = await choose(
            service, listens_source="listenbrainz", listenbrainz_user="night owl"
        )
        with pytest.raises(PlaylistError, match="did not answer"):
            await service.history.sync(connection)
        # Radio, discovery mixes, agents and tags still ask it.
        assert found.available
        similar = await found.similar_songs([("Ana Brandt", "Boats")], 10)
        assert [(a, t) for a, t, _ in similar] == [("Birch", "Hollow")]


async def test_listenbrainz_history_says_why_it_cannot_be_read(tmp_path: Path) -> None:
    async with service_at(tmp_path / "db", ai=False) as service:
        fake = FakeListenBrainz()
        listening(service, fake)
        connection = await choose(
            service, listens_source="listenbrainz", listenbrainz_user="nobody-here"
        )
        with pytest.raises(PlaylistError, match="knows no user"):
            await service.history.sync(connection)
        listening(service, fake, enabled=False)
        with pytest.raises(PlaylistError, match="turned off"):
            await service.history.sync(connection)


# --- similar songs -----------------------------------------------------------------------


def seeds() -> list[dict[str, Any]]:
    now = time.time()
    return [
        {"at": now - DAY, "artist": "Cloud Orchard", "title": "A Quiet Room", "album": "",
         "id": "n1", "plays": 4},
        {"at": now - DAY, "artist": "Ana Brandt", "title": "Paper Boats", "album": "",
         "plays": 1},
    ]  # fmt: skip


async def test_navidrome_s_own_similar_songs_when_chosen(tmp_path: Path) -> None:
    async with service_at(tmp_path / "db", ai=False) as service:
        navidrome = Navidrome()
        navidrome.similar["n1"] = [
            {"id": "x1", "artist": "Ilse Marek", "title": "Low Tide", "album": "Shore",
             "duration": 180},
        ]  # fmt: skip
        service.client.call = navidrome  # type: ignore[method-assign]
        fake = FakeListenBrainz()
        fake.song("Cloud Orchard", "A Quiet Room", [("Birch", "Hollow")])
        listening(service, fake)
        connection = await choose(service, similar_source="navidrome")
        found = await service.history.candidates(connection, seeds())
        named = {(c["artist"], c["title"]): c for c in found}
        assert named[("Ilse Marek", "Low Tide")]["album"] == "Shore"
        assert named[("Ilse Marek", "Low Tide")]["duration"] == 180
        assert ("Birch", "Hollow") not in named
        assert fake.requests == []  # ListenBrainz is not asked


async def test_listenbrainz_first_and_navidrome_s_own_for_seeds_it_does_not_know(
    tmp_path: Path,
) -> None:
    async with service_at(tmp_path / "db", ai=False) as service:
        navidrome = Navidrome()
        navidrome.similar["n1"] = [{"id": "x1", "artist": "Not", "title": "Asked"}]
        navidrome.similar["n9"] = [{"id": "x2", "artist": "Ilse Marek", "title": "Low Tide"}]
        # The second seed, known by its names only, is found in the library first.
        navidrome.play("Harbor", "n9", "Ana Brandt", "Paper Boats", 1, time.time())
        service.client.call = navidrome  # type: ignore[method-assign]
        fake = FakeListenBrainz()
        fake.song("Cloud Orchard", "A Quiet Room", [("Birch", "Hollow")])
        listening(service, fake)
        connection = await service.connection("owner")
        assert connection.similar_source == "listenbrainz"
        found = {(c["artist"], c["title"]) for c in await service.history.candidates(
            connection, seeds()
        )}  # fmt: skip
        assert {("Birch", "Hollow"), ("Ilse Marek", "Low Tide")} <= found
        assert ("Not", "Asked") not in found


async def test_a_refused_key_gets_listenbrainz_s_candidates(tmp_path: Path) -> None:
    async with service_at(tmp_path / "db", ai=False) as service:
        lastfm = FakeLastFm()
        lastfm.refuse = True
        service.history.http = httpx.AsyncClient(transport=lastfm.transport())
        fake = FakeListenBrainz()
        fake.song("Cloud Orchard", "A Quiet Room", [("Birch", "Hollow")])
        listening(service, fake)
        service.client.call = Navidrome()  # type: ignore[method-assign]
        connection = await choose(service, history_key=SecretStr(KEY), similar_source="lastfm")
        found = await service.history.candidates(connection, seeds())
        assert ("Birch", "Hollow") in {(c["artist"], c["title"]) for c in found}
        assert len(lastfm.requests) == 1  # refused once, then not asked
        assert service.history.lastfm_key(connection) is None
        await service.history.candidates(connection, seeds())
        assert len(lastfm.requests) == 1


# --- tags ----------------------------------------------------------------------------------


def track(ident: str, artist: str, title: str) -> Track:
    return Track(id=ident, artist=artist, title=title)


async def test_musicbrainz_tags_are_asked_in_batches_and_cached_by_source(tmp_path: Path) -> None:
    async with service_at(tmp_path / "db", ai=False) as service:
        fake = FakeListenBrainz()
        fake.tagged("Cloud Orchard", "A Quiet Room", [("Dream Pop", 4), ("seen live", 9)])
        fake.tagged("Ana Brandt", "Paper Boats", [], artist_tags=[("folk", 3), ("Ana Brandt", 2)])
        listening(service, fake)
        connection = await service.connection("owner")
        assert connection.tags_source == "musicbrainz"
        facts = Facts(service, connection)
        songs = [
            track("a", "Cloud Orchard", "A Quiet Room"),
            track("b", "Ana Brandt", "Paper Boats"),
        ]
        await facts.lookup_tags(songs)
        assert facts.song_tags == {"a": ["dream pop"], "b": ["folk"]}
        assert facts.tag_status == "used"
        # One lookup and one metadata request for both songs.
        assert len(fake.asked("/acr-lookup")) == 1
        assert len(fake.asked("/1/metadata/recording/")) == 1
        rows = await service.repo.store.fetchall("SELECT DISTINCT source FROM music_tags")
        assert [r[0] for r in rows] == ["musicbrainz"]
        # Cached: a second generation asks nothing.
        again = Facts(service, connection)
        await again.lookup_tags(songs)
        assert again.song_tags == facts.song_tags and len(fake.requests) == 2


async def test_old_last_fm_tags_stay_when_they_cannot_be_asked_again(tmp_path: Path) -> None:
    async with service_at(tmp_path / "db", ai=False) as service:
        store = service.repo.store
        old = time.time() - TAG_TTL - DAY
        for artist, title, tags in (
            ("Cloud Orchard", "A Quiet Room", ["dream pop"]),
            ("Ana Brandt", "Paper Boats", ["folk"]),
        ):
            await store.execute(
                "INSERT INTO music_tags VALUES (?, ?, 'lastfm', ?, ?)",
                [*tag_key(artist, title), json.dumps(tags), old],
            )
        songs = [
            track("a", "Cloud Orchard", "A Quiet Room"),
            track("b", "Ana Brandt", "Paper Boats"),
        ]
        # Last.fm chosen, the key refused: the old tags stay in use.
        lastfm = FakeLastFm()
        lastfm.refuse = True
        service.history.http = httpx.AsyncClient(transport=lastfm.transport())
        keyed = await choose(service, history_key=SecretStr(KEY), tags_source="lastfm")
        facts = Facts(service, keyed)
        await facts.lookup_tags(songs)
        assert facts.song_tags == {"a": ["dream pop"], "b": ["folk"]}
        assert facts.tag_status == "unavailable"
        # MusicBrainz chosen: its tags where it has some, Last.fm's old ones where it has none.
        fake = FakeListenBrainz()
        fake.tagged("Cloud Orchard", "A Quiet Room", [("shoegaze", 2)])
        listening(service, fake)
        free = await choose(service, tags_source="musicbrainz")
        facts = Facts(service, free)
        await facts.lookup_tags(songs)
        assert facts.song_tags == {"a": ["shoegaze"], "b": ["folk"]}
        # ... also while ListenBrainz is off (nothing asked).
        listening(service, fake, enabled=False)
        facts = Facts(service, free)
        await facts.lookup_tags(songs)
        assert facts.tag_status == "off" and facts.song_tags == {"a": ["shoegaze"], "b": ["folk"]}
        # None chosen: no tags at all.
        facts = Facts(service, await choose(service, tags_source="none"))
        await facts.lookup_tags(songs)
        assert facts.song_tags == {} and facts.tag_status == "off"


def test_the_migration_keeps_cached_tags_as_last_fm_s(tmp_path: Path) -> None:
    folder = Path(__file__).parents[2] / "src" / "shijhon" / "store" / "migrations"
    migrations = load_migrations(folder)
    conn = sqlite3.connect(tmp_path / "db")
    try:
        # (Whatever its number: the migrations before it, then all.)
        at = next(number for number, name, _ in migrations if "tag_sources" in name)
        apply_migrations(conn, migrations[: at - 1])
        conn.execute("INSERT INTO music_tags VALUES ('ana brandt', '', '[\"folk\"]', 1.0)")
        conn.commit()
        apply_migrations(conn, migrations)
        assert conn.execute("SELECT artist, source, tags FROM music_tags").fetchall() == [
            ("ana brandt", "lastfm", '["folk"]')
        ]
        # The same song may hold each source's tags.
        conn.execute("INSERT INTO music_tags VALUES ('ana brandt', '', 'musicbrainz', '[]', 2.0)")
    finally:
        conn.close()

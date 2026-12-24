"""Listening exclusions leave raw reports, explicit choices and other people alone."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

from shijhon.dashboard.auth import Session
from shijhon.dashboard.exclusions import Pages
from shijhon.dashboard.playlists import Pages as PlaylistsPages
from shijhon.playlists.candidates import candidates
from shijhon.playlists.model import Definition, PlaylistError, Track
from shijhon.playlists.prompt import context
from shijhon.playlists.service import Playlists
from shijhon.taste.account import Unavailable
from shijhon.taste.exclusions import exclude_song, undo_exclusion
from shijhon.taste.feedback import Learning, learning
from shijhon.taste.genres import genres
from shijhon.taste.logs import Exposure
from shijhon.views.collection_requests import _submissions
from tests.unit.test_collection_workspace import Dashboard
from tests.unit.test_discovery_candidates import music as music
from tests.unit.test_listening_sources import Navidrome
from tests.unit.test_taste import DAY, NOW, World, _call, iso
from tests.unit.test_taste import world as world

pytestmark = pytest.mark.anyio
FIRST = Track(id="s1", title="T", artist="River Birch")
SECOND = Track(id="s2", title="T", artist="Bay Wood")


async def test_snapshots_overlap_refresh_and_undo_belong_to_one_person(world: World) -> None:
    choices = world.taste.exclusions
    await world.song("s1", "album", [("a1", FIRST.artist)])
    _, single = await exclude_song(world.taste, "u1", FIRST)
    assert single and not (await exclude_song(world.taste, "u1", FIRST))[1]
    first = await choices.save("u1", "playlist", "rain", "Rain", [FIRST, FIRST, SECOND])
    assert (await choices.current("u1")).songs == {"s1", "s2"}
    assert (await choices.current("u2")).songs == set()
    assert not await undo_exclusion(world.taste, "u2", first)
    assert sorted(row["songs"] for row in await choices.choices("u1")) == [1, 2]
    assert not await choices.save("u1", "playlist", "rain", "Rain", [SECOND])
    replacement = await choices.save("u1", "playlist", "rain", "Rain", [SECOND], refresh=first)
    assert not await undo_exclusion(world.taste, "u1", first)
    with pytest.raises(PlaylistError):
        await choices.save("u1", "playlist", "rain", "Rain", [FIRST], refresh=first)
    assert (await choices.current("u1")).songs == {"s1", "s2"}
    assert await choices.undo("u1", replacement)
    assert (await choices.current("u1")).songs == {"s1"}
    await world.store.execute(
        "UPDATE collection_tracks SET song_id='replacement' WHERE song_id='s1'"
    )
    assert (await choices.current("u1")).songs == {"s1", "replacement"}
    assert await choices.undo("u1", single)
    assert not (await choices.current("u1")).songs
    await choices.save("u1", "playlist", "rain", "Rain", [FIRST])
    await choices.save("u2", "playlist", "rain", "Rain", [SECOND])
    assert "u1" in await world.taste.owners()
    await world.taste.forget("u1")
    assert "u1" not in await world.taste.owners()
    assert not await choices.choices("u1")
    assert (await choices.current("u2")).songs == {"s2"}
    with pytest.raises(PlaylistError):
        await exclude_song(world.taste, "u1", FIRST)


async def test_scrobbles_playback_reports_and_skips_stay_logged_but_stop_teaching(
    world: World,
) -> None:
    await world.song("s1", "album", [("a1", FIRST.artist)])
    await world.song("s2", "album", [("a2", SECOND.artist)])
    await world.store.execute(
        "UPDATE collection_tracks SET metadata=json_set(metadata,'$.genre','Jangle')"
        " WHERE song_id='s1'"
    )
    scrobble = _call("scrobble", "id=s1")
    report = _call("reportPlayback", "mediaId=s1&mediaType=song&positionMs=200000&state=stopped")
    world.logs.played("u1", "Player", _submissions(scrobble, NOW - DAY), "scrobble")
    world.logs.played("u1", "Player", _submissions(report, NOW), "report")
    world.logs.played("u2", "Player", _submissions(scrobble, NOW - DAY), "scrobble")
    await world.logs.flush()
    await world.store.execute(
        "INSERT INTO taste_skips(owner_id,app,started_at,song_id,kind,listened,history)"
        " VALUES('u1','Player',?,'s1','definite',5,'unplayed')",
        [NOW - 3 * DAY],
    )
    artist = (await world.profiles.compute("u1", None))["a1"]
    assert artist.play_count == 2 and artist.skips > 0
    assert await genres(world.taste, "u1") == [("Jangle", 2)]
    _, token = await exclude_song(world.taste, "u1", FIRST)
    assert not await world.profiles.artists("u1")
    assert not await world.profiles.compute("u1", None)
    assert await genres(world.taste, "u1") == []
    assert (await world.profiles.compute("u2", None))["a1"].play_count == 1
    assert len(await world.store.fetchall("SELECT * FROM taste_plays WHERE owner_id='u1'")) == 2
    assert len(await world.steering.skips("u1")) == 1
    await world.store.execute("INSERT INTO collection_favorites VALUES('u1','1','song','s1')")
    await world.store.execute("INSERT INTO taste_ratings VALUES('u1','song','s1',5,0,0)")
    artist = (await world.profiles.compute("u1", None))["a1"]
    assert artist.favorites and artist.rating and not artist.play_count
    assert await genres(world.taste, "u1") == [("Jangle", 2)]
    await undo_exclusion(world.taste, "u1", token)
    assert (await world.profiles.compute("u1", None))["a1"].play_count == 2


async def test_old_album_counts_use_only_the_identifiable_remaining_songs(world: World) -> None:
    await world.song("s1", "album", [("a1", FIRST.artist)])
    await world.song("s2", "album", [("a2", SECOND.artist)])
    world.logs.played("u1", "Player", [("s1", NOW), ("s2", NOW - DAY)], "report")
    await world.logs.flush()
    await exclude_song(world.taste, "u1", FIRST)
    world.answers["albums.recent"] = [
        {
            "id": "album",
            "artistId": "a1",
            "artist": FIRST.artist,
            "playCount": 101,
            "played": iso(0),
        },
        {"id": "other", "artistId": "a3", "artist": "Other", "playCount": 7, "played": iso(2)},
    ]
    ordinary = await world.account("u1")
    failing = False

    async def read(method, params):
        if method != "getAlbum":
            return await ordinary(method, params)
        assert dict(params)["id"] == "album"
        if failing:
            raise Unavailable
        return {
            "album": {
                "id": "album",
                "song": [
                    {
                        "id": "s1",
                        "artistId": "a1",
                        "artist": FIRST.artist,
                        "playCount": 98,
                        "played": iso(0),
                    },
                    {
                        "id": "s2",
                        "artistId": "a2",
                        "artist": SECOND.artist,
                        "playCount": 3,
                        "played": iso(1),
                    },
                ],
            }
        }

    artists = await world.profiles.compute("u1", read)
    assert "a1" not in artists
    assert artists["a2"].play_count == 3 and artists["a3"].play_count == 7
    failing = True
    artists = await world.profiles.compute("u1", read)
    assert "a1" not in artists and artists["a2"].play_count == 1


async def test_linked_exposure_never_counts_as_positive_or_ignored(world: World) -> None:
    catalog = FIRST.model_copy(update={"id": "sh.tr.demo.original"})
    async with world.store.transaction() as db:
        await world.logs.expose(
            db,
            "u1",
            "mix",
            "run",
            [
                Exposure("s1", {"source": "similar"}, catalog_id=catalog.id),
                *[Exposure(i, {"source": "sound"}) for i in ("s2", "s3", "s4")],
            ],
        )
    _, token = await exclude_song(world.taste, "u1", catalog)
    assert (await world.taste.exclusions.current("u1")).songs == {"s1", catalog.id}
    world.logs.played("u1", "Player", [("s1", NOW + 3)], "report")
    await world.logs.flush()
    world.now += DAY
    assert await learning(world.taste, "u1") == Learning()
    await undo_exclusion(world.taste, "u1", token)
    assert (await learning(world.taste, "u1")).rates["similar"] > 0.15
    await exclude_song(world.taste, "u1", SECOND)
    world.logs.played("u1", "Player", [("s3", NOW + 3), ("s4", NOW + 3)], "report")
    await world.logs.flush()
    world.now += 16 * DAY
    learned = await learning(world.taste, "u1")
    assert not learned.ignored and learned.rates["sound"] > 0.15


async def test_discovery_ignores_logged_imported_indexed_and_blended_plays(
    music: Playlists,
) -> None:
    owner = "owner"
    c = await music.connection(owner)
    t = music.taste
    now = int(time.time()) - 1
    t.logs.played(owner, "Player", [("one", now)], "report")
    await t.logs.flush()
    await t.store.execute(
        "INSERT INTO collection_history(owner_id,library_id,track_key,added_at,played_at)"
        " VALUES('owner','1','k-one',0,?)",
        [now],
    )
    client = Navidrome()
    client.play("Album a", "one", "Cloud Orchard", "Morning", 20, now)
    music.client.call = client  # type: ignore[method-assign]
    before = await candidates(music, c, Definition(), [], local=True)
    assert "two" in {s.track.id for s in before if s.track}
    track = Track(id="one", artist="Cloud Orchard", title="Morning")
    await exclude_song(t, owner, track)
    assert (await music.history.sync(c))[0] == []
    assert [s["id"] for s in (await music.history.sync(c, observed_only=True))[0]] == ["one"]
    native = c.model_copy(update={"listens_source": "navidrome"})
    assert not (await music.history.sync(native))[0]
    assert not await music.history.local_plays(native)
    assert (await music.history.sync(native, observed_only=True))[0][0]["plays"] == 20
    after = await candidates(music, c, Definition(), [], local=True)
    assert "two" not in {s.track.id for s in after if s.track}
    assert not await candidates(music, c, Definition(preset="on_repeat"), [], local=True)
    await t.store.execute(
        "INSERT INTO playlist_listens(owner,at,artist,title,album)"
        " VALUES('owner',?,'cloud ORCHARD','Morning','Album a')",
        [now],
    )
    for source in ("listenbrainz", "lastfm"):
        chosen = c.model_copy(update={"listens_source": source})
        assert not await music.history.local_plays(chosen)
    assert len(await t.store.fetchall("SELECT * FROM playlist_listens")) == 1


async def test_profile_started_before_a_change_cannot_restore_old_evidence(world: World) -> None:
    await world.song("s1", "album", [("a1", FIRST.artist)])
    world.logs.played("u1", "Player", [("s1", NOW)], "report")
    await world.logs.flush()
    ordinary = await world.account("u1")
    world.steering.follows_changed = AsyncMock()

    async def change_while_reading(method, params):
        if method == "getStarred2":
            await exclude_song(world.taste, "u1", FIRST)
        return await ordinary(method, params)

    assert await world.profiles.compute("u1", change_while_reading) == {}
    assert await world.profiles.artists("u1") == []
    world.steering.follows_changed.assert_awaited_once_with("u1")
    assert (await world.profiles.status("u1")).computed_at is None


async def test_history_in_an_ai_playlist_omits_excluded_plays_but_a_report_keeps_them(
    music: Playlists,
) -> None:
    owner = "owner"
    connection = await music.connection(owner)
    now = int(time.time()) - 1
    music.taste.logs.played(owner, "Player", [("one", now), ("two", now)], "report")
    await music.taste.logs.flush()
    await exclude_song(music.taste, owner, Track(id="one", artist="Cloud Orchard", title="Morning"))
    report = await context(music, connection, history=True, library=False)
    curation = await context(music, connection, history=True, library=False, for_taste=True)
    assert {s["title"] for s in report["history"]} == {"Morning", "Midday"}
    assert [s["title"] for s in curation["history"]] == ["Midday"]
    assert curation["history_complete"] and report["history_complete"]


async def test_controls_read_native_membership_reject_partial_refresh_and_undo_offline(
    music: Playlists,
) -> None:
    session = Session("one", "Test", "csrf", 9999999999, "owner")
    dash = Dashboard(None, owner=session.user_id)
    dash.services.playlists = music
    dash.services.taste = music.taste
    dash.env.filters["when"] = lambda t: "Today"
    notices = []
    dash._remember = lambda user, flash: notices.append(flash)
    dash._flash_for = lambda user, key: notices[-1] if notices else None
    page = Pages(PlaylistsPages(dash))
    one = {"id": "one", "title": "Morning", "artist": "Cloud Orchard", "albumId": "a"}
    two = {"id": "two", "title": "Midday", "artist": "Cloud Orchard", "albumId": "a"}
    playlist = {
        "id": "rain",
        "owner": "Friend",
        "name": "Rain & <mist>",
        "songCount": 1,
        "entry": [one],
    }
    offline = False

    async def read(connection, method, params=()):
        assert connection.user_id == "owner"
        if offline:
            raise PlaylistError("Offline")
        if method == "getPlaylists":
            return {"playlists": {"playlist": [playlist]}}
        if method == "search3":
            assert dict(params)["query"] == "Cloud"
            return {"searchResult3": {"song": [one, two]}}
        if method == "getPlaylist":
            assert dict(params)["id"] == "rain"
            return {"playlist": playlist}
        assert method == "getSong" and dict(params)["id"] == "two"
        return {"song": two}

    music.client.call = read  # type: ignore[method-assign]

    async def post(**form):
        request = Request({"type": "http", "method": "POST"})
        request.state.form = form
        response = await page.page(request, session)
        assert response.status_code == 303
        return notices[-1]

    async def html():
        request = Request({"type": "http", "method": "GET", "query_string": b"q=Cloud"})
        return (await page.page(request, session)).body.decode()

    rendered = await html()
    assert "Rain &amp; &lt;mist&gt;" in rendered and "Morning" in rendered
    assert "wherever you play them" in rendered and "Refresh" in rendered
    assert await music.taste.exclusions.choices("owner") == []
    assert (await post(action="playlist", item="rain", owner="other")).tone == "ok"
    (saved,) = await music.taste.exclusions.choices("owner")
    assert "Undo" in await html() and saved["token"] in await html()
    assert await music.taste.exclusions.choices("other") == []
    playlist["songCount"] = 2
    assert (await post(action="refresh", item="rain", token=saved["token"])).tone == "error"
    playlist["entry"] = [one, two]
    assert (await music.taste.exclusions.current("owner")).songs == {"one"}
    assert (await post(action="refresh", item="rain", token=saved["token"])).tone == "ok"
    assert (await music.taste.exclusions.current("owner")).songs == {"one", "two"}
    (saved,) = await music.taste.exclusions.choices("owner")
    assert (await post(action="song", item="two")).tone == "ok"
    offline = True
    assert "still undo" in await html()
    assert (await post(action="undo", token=saved["token"])).tone == "ok"
    assert (await music.taste.exclusions.current("owner")).songs == {"two"}


async def test_song_menu_adds_an_independent_choice_under_a_playlist_even_through_aliases(
    world: World,
) -> None:
    await world.store.execute(
        "INSERT INTO releases(ref,folder,album_id,title,artist,album_tags,data,created_at)"
        " VALUES ('demo:alb','fld','al','Tides','River Birch','{}','{}',1)"
    )
    await world.store.execute("INSERT INTO track_links VALUES ('demo:one','s1','demo:alb',1)")
    catalog = FIRST.model_copy(update={"id": "sh.tr.demo.one"})
    choices = world.taste.exclusions
    playlist = await choices.save("u1", "playlist", "rain", "Rain", [FIRST])
    _, single = await exclude_song(world.taste, "u1", catalog)
    assert single and not (await exclude_song(world.taste, "u1", FIRST))[1]
    assert await choices.undo("u1", playlist)
    ignored = await choices.current("u1")
    assert ignored.songs == {"s1", catalog.id}
    assert "al" in ignored.albums
    assert await choices.undo("u1", single)
    assert not (await choices.current("u1")).songs

"""Per-person settings, grant-scoped Undo and the listening opt-out."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import replace
from typing import Any

import pytest

from shijhon import new_releases
from shijhon.catalog.model import CatalogRef
from shijhon.playlists.model import Track
from shijhon.store import Store, apply_migrations
from shijhon.taste import Steering, changes
from shijhon.taste.logs import Exposure
from shijhon.taste.steering import Settings, SteeringError
from tests.unit.test_new_releases import World as Releases
from tests.unit.test_new_releases import days_ago, release
from tests.unit.test_taste import DAY, NOW, World, iso
from tests.unit.test_taste import world as world
from tests.unit.upgrades import at_schema

pytestmark = pytest.mark.anyio


def test_upgrading_keeps_ratings_and_requires_consent_for_new_reads() -> None:
    db, migrations = at_schema(53)
    db.execute("INSERT INTO taste_settings VALUES ('u1',0,0,'dashboard',12)")
    db.execute(
        "INSERT INTO playlist_owners (id, username, connection, generation)"
        " VALUES ('u1','first','{}','v1')"
    )
    db.execute(
        "INSERT INTO playlist_agent_tokens (id,owner,library,name,scopes,created)"
        " VALUES ('agent','u1','1','The Scout','[]',1)"
    )
    db.execute("INSERT INTO agent_oauth_clients VALUES ('c','{}',1)")
    db.execute("INSERT INTO agent_oauth_tokens VALUES ('tok','access','c','agent','r','[]',9,0)")
    db.executemany(
        "INSERT INTO agent_oauth_flows VALUES (?,'c','{}','csrf',9,?)",
        [("not-started", ""), ("consenting", "u1")],
    )
    assert apply_migrations(db, migrations[:54]) == 54
    assert db.execute("SELECT * FROM taste_settings").fetchone() == (
        "u1",
        0,
        0,
        "dashboard",
        12,
        0,
        "rolling",
        80,
        90,
        90,
    )
    assert db.execute(
        "SELECT id, expires, discovery_consent FROM agent_oauth_tokens"
    ).fetchone() == (
        "tok",
        9,
        0,
    )
    assert dict(db.execute("SELECT id, expires FROM agent_oauth_flows")) == {
        "not-started": 9,
        "consenting": 0,
    }
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("UPDATE taste_settings SET prompt_percent=0")
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    db.close()


async def _settings(steering: Steering, stop: bool, *, share: int = 42) -> None:
    await steering.set_preferences(
        "u1",
        stop_learning=stop,
        new_music="weekly",
        mix_percent=share,
        prompt_percent=100,
        agent_percent=1,
    )


async def test_preferences_are_independent_and_the_switch_survives_restart(world: World) -> None:
    steering = world.steering
    assert await steering.settings("u1") == Settings()
    await steering.set_rating_steering("u1", False, source="dashboard")
    await _settings(steering, True)
    await steering.set_earlier_ratings("u1", False, source="dashboard")
    another = Steering(world.store)
    await another.load()
    assert another.stopped("u1") and not another.stopped("u2")
    assert await another.settings("u2") == Settings()
    expected = Settings(False, False, "dashboard", NOW, True, "weekly", 42, 100, 1)
    assert await another.settings("u1") == expected
    for invalid in (0, 101, True):
        with pytest.raises(SteeringError):
            await _settings(steering, False, share=invalid)
    assert await another.settings("u1") == expected


async def test_pause_keeps_explicit_choices_and_old_plays_but_stops_learning(world: World) -> None:
    await world.song("s1", "album", [("a1", "Mira Quill")])
    world.logs.played("u1", "Tempo", [("s1", NOW - DAY)], "scrobble")
    await world.logs.flush()
    await world.profiles.compute("u1", None)
    assert (await world.profiles.artists("u1"))[0].play_count == 1
    world.logs.played("u1", "Tempo", [("s1", NOW)], "report")
    world.logs.now_playing("u1", "Tempo", "s1", 0)
    world.logs.exposed("u1", "radio", "seed", [Exposure("s1", {})])
    world.logs.rated("u1", "s1", 1)
    await _settings(world.steering, True)
    assert await world.profiles.artists("u1") == []
    for owner in ("u1", "u2"):
        world.logs.played(owner, "Tempo", [("s1", NOW)], "scrobble")
        world.logs.now_playing(owner, "Tempo", "s1", 0)
        async with world.store.transaction() as db:
            await world.logs.expose(
                db, owner, "mix", "run", [Exposure("s1", {}, catalog_id="sh.tr.demo.1")]
            )
    assert await world.logs.flush() == 3
    assert world.steering.hidden_now("u1").songs == {"s1"}
    assert not world.steering.hidden_now("u2")
    assert [
        tuple(r)
        for r in await world.store.fetchall(
            "SELECT owner_id,played_at FROM taste_plays ORDER BY owner_id"
        )
    ] == [("u1", NOW - DAY), ("u2", NOW)]
    assert [r[0] for r in await world.store.fetchall("SELECT owner_id FROM taste_now_playing")] == [
        "u2"
    ]
    assert [
        tuple(r)
        for r in await world.store.fetchall("SELECT owner_id,catalog_id FROM taste_exposures")
    ] == [("u2", "sh.tr.demo.1")]
    world.answers["starred"] = {"artist": [{"id": "a2", "name": "Tobin Vale"}]}
    world.answers["songs"] = [{"id": "s1", "userRating": 1}]
    world.answers["albums.recent"] = [
        {"id": "album", "artistId": "a1", "artist": "Mira Quill", "playCount": 7, "played": iso(0)}
    ]
    artists = await world.profiles.compute("u1", await world.account("u1"))
    assert artists["a2"].favorite and not artists["a1"].plays
    assert artists["a1"].rating == -1
    assert await world.profiles.log_days("u1") == 0
    await _settings(world.steering, False)
    assert await world.profiles.log_days("u1") == 1
    artists = await world.profiles.compute("u1", await world.account("u1"))
    assert artists["a1"].play_count == 7


async def test_pause_during_alias_resolution_discards_pending_writes(world: World) -> None:
    async def lookup(ident: str) -> str:
        await _settings(world.steering, True)
        await _settings(world.steering, False)
        return "s1"

    world.logs.native = lookup
    world.logs.now_playing("u1", "Tempo", "sh.tr.demo.1", 2)
    world.logs.played("u1", "Tempo", [("s1", NOW)], "report")
    world.logs.played("u2", "Tempo", [("s1", NOW)], "report")
    assert await world.logs.flush() == 1
    assert [r[0] for r in await world.store.fetchall("SELECT owner_id FROM taste_plays")] == ["u2"]
    assert not await world.store.fetchall("SELECT * FROM taste_now_playing")


async def _grants(store: Store) -> None:
    await store.execute(
        "INSERT INTO playlist_owners (id, username, connection, generation)"
        " VALUES ('u1','first','{}','v1')"
    )
    for agent in ("first", "second"):
        await store.execute(
            "INSERT INTO playlist_agent_tokens (id,owner,library,name,scopes,created)"
            " VALUES (?,'u1','1',?, ?,0)",
            [agent, agent.title(), '["steer"]'],
        )


def _choice(action: str, kind: str = "artist", ident: str = "a1") -> dict[str, str]:
    return dict(action=action, kind=kind, item_id=ident, name="Mira Quill", note="Try this")


async def test_agent_batch_checks_grants_and_charges_committed_requests_once(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _grants(world.store)
    monkeypatch.setattr(changes, "AGENT_CHANGES_PER_DAY", 2)
    steer = world.steering.agent_changes
    proposed = [_choice("boost")]
    with pytest.raises(SteeringError):
        await steer("u2", "first", proposed, idempotency_key="key")
    with pytest.raises(SteeringError):
        await steer("u1", "first", [*proposed, _choice("boost", "song")], idempotency_key="key")
    preview = await steer(
        "u1", "first", proposed, rating_steering=False, idempotency_key="", dry_run=True
    )
    assert preview["remaining"] == 2 and preview["changes"][0]["result"] == "would_change"
    assert not await world.steering.entries("u1")
    assert (await world.steering.settings("u1")).rating_steering
    assert not await world.steering.agent_history("u1")
    result = await steer("u1", "first", proposed, rating_steering=False, idempotency_key="key")
    assert result["remaining"] == 0 and result["rating_undo_id"]
    assert result == await steer(
        "u1", "first", proposed, rating_steering=False, idempotency_key="key"
    )
    entry = (await world.steering.entries("u1"))[0]
    assert (entry.agent_id, entry.note) == ("first", "Try this")
    with pytest.raises(SteeringError, match="different"):
        await steer("u1", "first", [_choice("hide")], idempotency_key="key")
    with pytest.raises(SteeringError, match="today"):
        await steer("u1", "first", [_choice("hide")], idempotency_key="next")
    assert not world.steering.hidden_now("u1")
    world.now += DAY
    await steer("u1", "first", [_choice("hide")], idempotency_key="next")
    await world.store.execute("UPDATE playlist_agent_tokens SET revoked=1 WHERE id='first'")
    with pytest.raises(SteeringError, match="Reconnect"):
        await steer("u1", "first", proposed, rating_steering=False, idempotency_key="key")
    assert await world.steering.undo_agent("u1", "first") == 3
    assert not world.steering.hidden_now("u1")
    assert (await world.steering.settings("u1")).rating_steering
    assert not await world.steering.entries("u1")
    await world.taste.forget("u1")
    assert not await world.store.fetchall("SELECT * FROM taste_agent_requests")


async def test_agent_undo_restores_the_original_and_preserves_later_choices(world: World) -> None:
    await _grants(world.store)
    steering = world.steering
    old = await steering.steer("u1", "boost", "artist", "a1", source="dashboard")
    await steering.steer("u1", "hide", "song", "s1", source="dashboard")
    await steering.agent_changes(
        "u1",
        "first",
        [_choice("less"), _choice("unhide", "song", "s1")],
        rating_steering=False,
        idempotency_key="key",
    )
    changed = await steering.agent_changes(
        "u1", "second", [_choice("clear")], idempotency_key="key"
    )
    assert not await steering.entries("u1")
    # Undoing a different agent never revives or replaces a later decision.
    await steering.set_rating_steering("u1", False, source="dashboard")
    assert await steering.undo_agent("u2", "first") == 0
    assert await steering.undo_agent("u1", "first") == 2
    assert not (await steering.settings("u1")).rating_steering
    assert not (await steering.levels("u1")).artists
    assert steering.hidden_now("u1").songs == {"s1"}
    assert await steering.undo_agent("u1", "second", undo_id=changed["changes"][0]["undo_id"]) == 1
    assert old in await steering.entries("u1")
    await steering.agent_changes("u1", "first", [_choice("less")], idempotency_key="later")
    await steering.steer("u1", "turn_off", "artist", "a1", source="dashboard")
    assert await steering.undo_agent("u1", "first") == 0
    assert (await steering.levels("u1")).artists["a1"] < 1


async def test_agent_follows_can_be_undone_after_a_newer_personal_choice(world: World) -> None:
    await _grants(world.store)
    scene = Releases(world.store)
    await scene.releases.follow("u1", "a1", "Mira Quill", "always", source="dashboard")
    await scene.steering.agent_changes(
        "u1",
        "first",
        [_choice("stop_following"), _choice("always_follow", ident="a2")],
        idempotency_key="key",
    )
    assert (await scene.releases.follows("u1"))["a1"][1] == "never"
    await scene.releases.follow("u1", "a2", "Tobin Vale", "auto", source="dashboard")
    assert await scene.steering.undo_agent("u1", "first") == 1
    assert await scene.releases.follows("u1") == {"a1": ("Mira Quill", "always")}


async def test_hidden_aliases_artist_credits_and_catalog_tune_snapshots(world: World) -> None:
    await world.song("s1", "al", [("a1", "Mira Quill"), ("a2", "Tobin Vale")])
    await world.store.execute(
        "INSERT INTO releases(ref,folder,album_id,title,artist,album_tags,data,created_at)"
        " VALUES ('demo:alb','fld','al','Tides','Mira Quill','{}','{}',1)"
    )
    await world.store.execute("INSERT INTO track_links VALUES ('demo:one','s1','demo:alb',1)")
    song = Track(id="sh.tr.demo.one", artist="Mira Quill", title="Surf", release="demo:alb")
    native = Track(id="s1", artist="Mira Quill", title="Surf")
    reaction = await world.steering.steer(
        "u1", "not_for_me", "song", song.id, source="dashboard", track=song
    )
    assert reaction.track == song
    assert world.steering.hidden_now("u1").songs == {song.id, native.id}
    await world.steering.undo("u1", reaction.id, source="dashboard")
    assert (await world.steering.entries("u1", undone=True))[0].track is None
    await world.steering.steer("u1", "hide", "artist", "a2", source="dashboard", name="Tobin Vale")
    duet = Track(id="sh.tr.demo.two", artist="Corin Ash feat. Tobin Vale", title="Drift")
    assert await world.steering.hidden_tracks("u1", [song, native, duet]) == {
        song.id,
        native.id,
        duet.id,
    }
    assert not await world.steering.hidden_tracks("u2", [song, native, duet])
    await world.steering.steer("u2", "hide", "album", "sh.al.demo.alb", source="dashboard")
    assert world.steering.hidden_now("u2").albums == {"al", "sh.al.demo.alb"}


async def test_stopping_learning_drops_play_based_release_picks_at_once(world: World) -> None:

    scene = Releases(world.store)
    scene.artist("a1", "Mira Quill")
    scene.account("u1").recent = [
        {"id": "al", "artistId": "a1", "artist": "Mira Quill", "playCount": 7, "played": iso(0)}
    ]
    scene.catalog.add("Mira Quill", release("one", "Tides", "Mira Quill", days_ago(3)))
    scene.artist("a2", "Tobin Vale")
    scene.catalog.add("Tobin Vale", release("two", "Surf", "Tobin Vale", days_ago(3)))
    await scene.releases.follow("u1", "a2", "Tobin Vale", "always", source="dashboard")
    await scene.releases.turn_on("u1", "First")
    await scene.releases.check("u1")
    assert set(await scene.titles("u1")) == {"Tides", "Surf"}
    await _settings(scene.steering, True)
    assert await scene.titles("u1") == ["Surf"]
    assert [a.name for a in await scene.releases.artists("u1")] == ["Tobin Vale"]
    assert [r.title for r in await scene.releases.newest("u1", "First")] == ["Surf"]
    await scene.releases.check("u1")
    assert await scene.titles("u1") == ["Surf"]


async def test_two_skips_of_the_same_song_do_not_break_the_hourly_pass(world: World) -> None:
    for app in ("Tempo", "Chords"):
        world.now = NOW - 3600
        world.logs.now_playing("u1", app, "s1", None)
        world.now += 3
        world.logs.now_playing("u1", app, "s2", None)
    world.now = NOW
    await world.logs.flush()
    assert await world.logs.derive_skips() == 2


async def test_failure_refreshing_hidden_ids_does_not_duplicate_committed_plays(
    world: World,
) -> None:
    async def fail(owner: str) -> object:
        raise RuntimeError("interrupted")

    world.logs.refresh_hidden = fail
    world.logs.rated("u1", "s1", 1)
    world.logs.played("u1", "Tempo", [("s1", NOW)], "report")
    with pytest.raises(RuntimeError, match="interrupted"):
        await world.logs.flush()
    assert await world.logs.flush() == 0
    assert len(await world.store.fetchall("SELECT * FROM taste_plays")) == 1


async def test_replay_checks_original_input_even_if_the_resolved_target_changed(
    world: World,
) -> None:
    await _grants(world.store)
    change = world.steering.agent_changes
    result = await change(
        "u1", "first", [_choice("boost")], idempotency_key="key", input_hash="original"
    )
    altered = [_choice("boost", ident="a2")]
    assert (
        await change("u1", "first", altered, idempotency_key="key", input_hash="original") == result
    )
    assert (await world.steering.levels("u1")).artists == {"a1": 1.5}
    with pytest.raises(SteeringError, match="different"):
        await change("u1", "first", altered, idempotency_key="key", input_hash="other")


async def test_high_ratings_only_protect_skipped_songs_while_enabled(world: World) -> None:
    await world.song("s1", "al", [("a1", "Mira Quill")])
    world.logs.rated("u1", "s1", 5)
    await world.logs.flush()
    await world.store.execute(
        "INSERT INTO taste_skips VALUES ('u1','Tempo',?,'s1','definite',5,0,'unplayed')", [NOW - 30]
    )
    first = await world.profiles.compute("u1", None)
    assert first["a1"].skips == 0
    await world.steering.set_rating_steering("u1", False, source="dashboard")
    second = await world.profiles.compute("u1", None)
    assert second["a1"].skips > 0 and second["a1"].rating == 0


async def test_love_can_be_the_first_evidence_of_a_native_or_catalog_artist(world: World) -> None:
    scene = Releases(world.store)
    await world.song("s1", "al", [("a1", "Mira Quill")])
    await scene.steering.steer("u1", "love", "song", "s1", source="dashboard", artist_id="a1")
    for ident in ("one", "two"):
        track = Track(id="sh.tr.test." + ident, title=ident, artist="Tobin Vale feat. Ines Marrow")
        await scene.steering.steer(
            "u1",
            "love",
            "song",
            track.id,
            source="dashboard",
            artist_id="name:tobinvale",
            track=track,
        )
    scene.account("u1")
    scene.artist("a1", "Mira Quill")
    scene.catalog.add("Tobin Vale", release("one", "Surf", "Tobin Vale", days_ago(3)))
    await scene.releases.turn_on("u1", "First")
    await scene.releases.check("u1")
    artists = await scene.taste.artists("u1")
    assert {(a.name, a.rating) for a in artists} == {("Tobin Vale", 2), ("Mira Quill", 1)}
    assert await scene.titles("u1") == ["Surf"]


async def test_removal_during_a_rating_read_never_brings_back_the_account(world: World) -> None:
    world.answers["songs"] = [{"id": "s1", "userRating": 1}]
    read = await world.account("u1")

    async def delayed(method: str, params: Sequence[tuple[str, str]]) -> dict[str, Any]:
        answer = await read(method, params)
        if method == "search3":
            await world.taste.forget("u1")
        return answer

    assert await world.profiles.compute("u1", delayed) == {}
    assert not await world.taste.owners()
    assert not world.steering.hidden_now("u1")


@pytest.mark.parametrize("during", ["stop", "off", "remove"])
async def test_a_delayed_score_cannot_restore_an_old_ranking(
    during: str, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    scene = Releases(world.store)
    scene.account("u1").starred = {
        "artist": [scene.artist("a1", "Mira Quill"), scene.artist("a2", "Tobin Vale")]
    }
    duet = release("one", "Surf", "Mira Quill feat. Tobin Vale", days_ago(3))
    scene.catalog.add("Mira Quill", duet)
    scene.catalog.add("Tobin Vale", duet)
    await scene.releases.turn_on("u1", "First")
    await scene.releases.check("u1")
    fetch = world.store.fetchall
    assert (await scene.releases.ranking("u1"))["test:one"].artist_id == "a1"

    async def delayed(sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        rows = await fetch(sql, params)
        monkeypatch.setattr(world.store, "fetchall", fetch)
        if during == "stop":
            await scene.releases.follow("u1", "a1", "Mira Quill", "never", source="dashboard")
        elif during == "off":
            await scene.releases.turn_off("u1")
        else:
            await world.taste.forget("u1")
        return rows

    monkeypatch.setattr(world.store, "fetchall", delayed)
    await scene.releases._score("u1", "test")
    rows = await fetch("SELECT artist_id FROM new_release_scores")
    assert [r[0] for r in rows] == (["a2"] if during == "stop" else [])


async def test_saved_release_hides_apply_before_the_cut_and_undo_without_rescoring(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    scene = Releases(world.store)
    scene.artist("a1", "Mira Quill")
    scene.artist("a2", "Tobin Vale")
    top = replace(
        release("one", "Tides", "Mira Quill", days_ago(1)), artist_refs=(CatalogRef("test", "m"),)
    )
    next_best = release("two", "Surf", "Tobin Vale", days_ago(3))
    scene.catalog.add("Mira Quill", top)
    scene.catalog.add("Tobin Vale", next_best)
    monkeypatch.setattr(new_releases, "SHOWN_MAX", 1)
    for owner in ("u1", "u2"):
        scene.account(owner)
        await scene.releases.turn_on(owner, owner)
        await scene.releases.follow(owner, "a1", "Mira Quill", "always", source="dashboard")
        await scene.releases.follow(owner, "a2", "Tobin Vale", "always", source="dashboard")
        await scene.releases.check(owner)
        assert await scene.releases.newest(owner, owner) == [top]
    for ident in ("a1", "sh.ar.test.m", "name:miraquill"):
        choice = await scene.steering.steer("u1", "hide", "artist", ident, source="dashboard")
        assert await scene.releases.listed("u1", "u1") == [next_best]
        assert await scene.releases.newest("u1", "u1") == [next_best]
        assert await scene.releases.newest("u2", "u2") == [top]
        await scene.steering.undo("u1", choice.id, source="dashboard")
        assert await scene.releases.newest("u1", "u1") == [top]
    await world.store.execute(
        "INSERT INTO releases(ref,folder,album_id,title,artist,album_tags,data,created_at)"
        " VALUES ('test:one','fld','al','Tides','Mira Quill','{}','{}',1)"
    )
    world.logs.refresh_hidden = scene.steering.refresh
    world.logs.rated("u1", "al", 1)
    await world.logs.flush()
    assert await scene.releases.listed("u1", "u1") == [next_best]
    assert await scene.releases.newest("u2", "u2") == [top]
    await scene.steering.set_rating_steering("u1", False, source="dashboard")
    assert await scene.releases.newest("u1", "u1") == [top]
    assert scene.releases.checks == 2


async def test_an_existing_rating_changed_in_navidrome_is_no_longer_earlier(world: World) -> None:
    world.answers["songs"] = [{"id": "s1", "userRating": 1}, {"id": "s2", "userRating": 4}]
    await world.profiles.compute("u1", await world.account("u1"))
    await world.steering.set_earlier_ratings("u1", False, source="dashboard")
    assert not world.steering.hidden_now("u1")
    world.now += 8 * DAY
    world.answers["songs"][1]["userRating"] = 1
    await world.profiles.compute("u1", await world.account("u1"))
    assert world.steering.hidden_now("u1").songs == {"s2"}
    assert (await world.steering.ratings("u1")).earlier_one_star == 1

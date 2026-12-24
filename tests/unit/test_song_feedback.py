"""Reversible personal choices on songs already shown by Discovery."""

from __future__ import annotations

import pytest

from shijhon.dashboard.discovery import favorites, lead_artist, song_feedback, undo_feedback
from shijhon.playlists.model import Track
from shijhon.taste.feedback import mark_loves
from shijhon.taste.steering import Steering, SteeringError
from tests.unit.test_taste import DAY, NOW, World
from tests.unit.test_taste import world as world

pytestmark = pytest.mark.anyio
FIRST = Track(id="sh.tr.demo.one", artist="Mira Quill feat. Tobin Vale", title="Tides")


async def _linked(world: World) -> None:
    await world.song("s1", "al", [("a1", "Mira Quill"), ("a2", "Tobin Vale")])
    await world.store.execute(
        "INSERT INTO releases(ref,folder,album_id,title,artist,album_tags,data,created_at)"
        " VALUES ('demo:alb','fld','al','Tides','Mira Quill','{}','{}',1)"
    )
    for ref in ("demo:one", "demo:two"):
        await world.store.execute("INSERT INTO track_links VALUES (?,'s1','demo:alb',1)", [ref])


async def test_temporary_hides_expire_in_memory_across_aliases_and_restart(world: World) -> None:
    await _linked(world)
    _, undo = await song_feedback(world.taste, "u1", FIRST, "snooze")
    hidden = world.steering.hidden_now("u1")
    assert hidden.songs == {"s1", "sh.tr.demo.one", "sh.tr.demo.two"}
    assert not world.steering.hidden_now("u2")
    assert not await undo_feedback(world.taste, "u2", undo)
    world.now += DAY
    assert await world.steering.snooze("u1", "s1", "Tides") is None
    other = await world.steering.snooze("u1", "s2", "Sand")
    assert other is not None
    assert await world.steering.hidden_tracks("u1", [FIRST]) == {FIRST.id}
    loaded = Steering(world.store, clock=lambda: world.now, library_id="1")
    await loaded.load()
    world.now = NOW + 30 * DAY - 1
    assert loaded.hidden_now("u1").songs == hidden.songs | {"s2"}
    world.now += 1
    assert loaded.hidden_now("u1").songs == {"s2"}
    assert not world.steering.hidden_now("u1").hides("s1")
    assert not await undo_feedback(world.taste, "u1", undo)
    assert [s["name"] for s in await loaded.snoozes("u1")] == ["Sand"]
    assert not await world.steering.hidden_tracks("u1", [FIRST])
    world.now += DAY
    assert not loaded.hidden_now("u1")
    assert not await loaded.snoozes("u1")
    # Old Undo never cancels a subsequent hide of this song.
    _, newer = await song_feedback(world.taste, "u1", FIRST, "snooze")
    assert undo != newer
    assert not await undo_feedback(world.taste, "u1", undo)
    assert await undo_feedback(world.taste, "u1", newer)
    assert not world.steering.hidden_now("u1")


async def test_temporary_hide_never_removes_an_independent_decision(world: World) -> None:
    await _linked(world)
    assert await world.steering.snooze("u1", "s1", "Tides")
    assert await world.steering.snooze("u1", "s2", "Sand")
    _, undo = await song_feedback(world.taste, "u1", FIRST, "hide_song")
    world.logs.rated("u1", "s1", 1)
    await world.logs.flush()
    await world.steering.steer("u1", "hide", "song", "s2", source="dashboard")
    world.now += 31 * DAY
    assert world.steering.hidden_now("u1").hides("s1")
    assert world.steering.hidden_now("u1").hides("s2")
    assert await undo_feedback(world.taste, "u1", undo)
    assert world.steering.hidden_now("u1").hides("s1")
    await world.logs.maintain()
    assert not await world.store.fetchall("SELECT * FROM taste_snoozes")


async def test_feedback_restores_previous_song_reaction_and_consumption(world: World) -> None:
    taste = world.taste
    _, love = await song_feedback(taste, "u1", FIRST, "love")
    old = (await taste.steering.entries("u1"))[0]
    assert old.track == FIRST and old.artist_id == "name:miraquill"
    await world.store.execute("UPDATE taste_steering SET consumed_at=?", [NOW])
    assert not (await song_feedback(taste, "u1", FIRST, "love"))[1]
    _, reject = await song_feedback(taste, "u1", FIRST, "not_for_me")
    assert taste.steering.hidden_now("u1").hides(FIRST.id)
    assert not await undo_feedback(taste, "u1", love)
    assert not await undo_feedback(taste, "u2", reject)
    assert await undo_feedback(taste, "u1", reject)
    assert not taste.steering.hidden_now("u1")
    assert await taste.steering.entries("u1") == [old]
    row = await world.store.fetchone("SELECT consumed_at FROM taste_steering WHERE id=?", [old.id])
    assert row and row[0] == NOW
    assert await undo_feedback(taste, "u1", love)
    assert not await undo_feedback(taste, "u1", love)
    assert not await taste.steering.entries("u1")
    assert not await world.store.fetchall("SELECT * FROM taste_steering WHERE track IS NOT NULL")
    assert not await world.store.fetchall("SELECT * FROM taste_ratings")


async def test_linked_love_counts_once_and_undo_restores_the_original_pick(world: World) -> None:
    await _linked(world)
    taste = world.taste
    native = FIRST.model_copy(update={"id": "s1"})
    sibling = FIRST.model_copy(update={"id": "sh.tr.demo.two"})
    _, love = await song_feedback(taste, "u1", FIRST, "love")
    old = (await taste.steering.entries("u1"))[0]
    assert old.track == FIRST
    for track in (native, sibling):
        assert not (await song_feedback(taste, "u1", track, "love"))[1]
    assert await taste.steering.entries("u1") == [old]
    assert (await world.profiles.compute("u1", None))["a1"].rating == 1
    async with world.store.transaction() as db:
        await mark_loves(db, "u1", [native], ["s1"], NOW)
    _, reject = await song_feedback(taste, "u1", native, "not_for_me")
    assert taste.steering.hidden_now("u1").songs == {FIRST.id, native.id, sibling.id}
    assert not taste.steering.hidden_now("u2")
    assert not await undo_feedback(taste, "u1", love)
    assert await undo_feedback(taste, "u1", reject)
    assert not taste.steering.hidden_now("u1")
    assert await taste.steering.entries("u1") == [old]
    row = await world.store.fetchone("SELECT consumed_at FROM taste_steering WHERE id=?", [old.id])
    assert row and row[0] == NOW
    assert await undo_feedback(taste, "u1", love)


async def test_linked_love_replaces_only_not_for_me_and_keeps_other_hides(world: World) -> None:
    await _linked(world)
    taste = world.taste
    native = FIRST.model_copy(update={"id": "s1"})
    songs = {FIRST.id, "s1", "sh.tr.demo.two"}
    _, reject = await song_feedback(taste, "u1", FIRST, "not_for_me")
    old = (await taste.steering.entries("u1"))[0]
    _, love = await song_feedback(taste, "u1", native, "love")
    assert not taste.steering.hidden_now("u1")
    _, temporary = await song_feedback(taste, "u1", FIRST, "snooze")
    assert await undo_feedback(taste, "u1", love)
    assert await taste.steering.entries("u1") == [old]
    assert taste.steering.hidden_now("u1").songs == songs
    _, permanent = await song_feedback(taste, "u1", FIRST, "hide_song")
    await song_feedback(taste, "u1", native, "love")
    assert not await undo_feedback(taste, "u1", reject)
    assert await undo_feedback(taste, "u1", temporary)
    assert taste.steering.hidden_now("u1").songs == songs
    assert await undo_feedback(taste, "u1", permanent)
    assert not taste.steering.hidden_now("u1")


async def test_new_link_reconciles_prior_reactions_on_repeat(world: World) -> None:
    native = FIRST.model_copy(update={"id": "s1"})
    await song_feedback(world.taste, "u1", FIRST, "not_for_me")
    await song_feedback(world.taste, "u1", native, "love")
    await _linked(world)
    assert not (await song_feedback(world.taste, "u1", FIRST, "love"))[1]
    assert not world.steering.hidden_now("u1")
    assert [e.item_id for e in await world.steering.entries("u1")] == [native.id]


async def test_catalog_boost_follows_unique_native_artist_and_yields_to_less(world: World) -> None:
    taste = world.taste
    _, more = await song_feedback(taste, "u1", FIRST, "more")
    assert (await world.steering.levels("u1")).artists == {"name:miraquill": 1.5}
    await _linked(world)
    await song_feedback(taste, "u1", FIRST, "love")
    profile = await world.profiles.compute("u1", None)
    assert list(profile) == ["a1"]
    assert (await world.steering.levels("u1")).artists == {"a1": 1.5}
    assert [a.artist_id for a, _ in await world.profiles.steered("u1")] == ["a1"]
    assert (await favorites(taste, "u1", 0))["levels"]["a1"].action == "boost"
    _, less = await song_feedback(taste, "u1", FIRST, "less")
    assert (await world.steering.levels("u1")).artists == {"a1": 0.25}
    assert (await favorites(taste, "u1", 0))["levels"]["a1"].action == "turn_off"
    assert [(a.artist_id, v) for a, v in await world.profiles.steered("u1")] == [
        ("a1", profile["a1"].affinity * 0.25)
    ]
    assert await undo_feedback(taste, "u1", less)
    assert (await world.steering.levels("u1")).artists == {"a1": 1.5}
    assert await undo_feedback(taste, "u1", more)
    assert not (await world.steering.levels("u1")).artists


async def test_catalog_love_resolves_to_new_native_credit_on_recompute(world: World) -> None:
    await song_feedback(world.taste, "u1", FIRST, "love")
    assert list(await world.profiles.compute("u1", None)) == ["name:miraquill"]
    await _linked(world)
    profile = await world.profiles.compute("u1", None)
    assert list(profile) == ["a1"]
    assert profile["a1"].name == "Mira Quill" and profile["a1"].rating == 1


async def test_name_only_choice_does_not_merge_or_boost_homonyms(world: World) -> None:
    await song_feedback(world.taste, "u1", FIRST, "more")
    for ident in ("a1", "a2"):
        await world.store.execute(
            "INSERT INTO taste_artists (owner_id, artist_id, name, affinity)"
            " VALUES ('u1', ?, 'Mira Quill', 2)",
            [ident],
        )
    assert await lead_artist(world.taste, "u1", FIRST) == "name:miraquill"
    await world.steering.steer(
        "u1", "turn_off", "artist", "a1", name="Mira Quill", source="dashboard"
    )
    result = await world.profiles.steered("u1")
    assert [(artist.artist_id, value) for artist, value in result] == [("a2", 2), ("a1", 0.5)]
    assert (await world.steering.levels("u1")).artists == {"a1": 0.25}
    # One listener's evidence never resolves a name on another account.
    await song_feedback(world.taste, "u2", FIRST, "more")
    assert (await world.steering.levels("u2")).artists == {"name:miraquill": 1.5}


async def test_artist_feedback_targets_only_the_lead_and_preserves_agent_undo(world: World) -> None:
    await _linked(world)
    await world.store.execute(
        "INSERT INTO playlist_owners (id,username,connection,generation)"
        " VALUES ('u1','first','{}','v1')"
    )
    await world.store.execute(
        "INSERT INTO playlist_agent_tokens (id,owner,library,name,scopes,created)"
        " VALUES ('agent','u1','1','Scout','[\"steer\"]',0)"
    )
    steer = world.steering
    await steer.agent_changes(
        "u1",
        "agent",
        [{"action": "boost", "kind": "artist", "item_id": "a1", "name": "Mira Quill"}],
        idempotency_key="test-key",
    )
    prior = await steer.agent_history("u1")
    message, less = await song_feedback(world.taste, "u1", FIRST, "less")
    assert "Mira Quill" in message and "Tobin Vale" not in message
    assert (await steer.levels("u1")).artists == {"a1": 0.25}
    assert not await steer.agent_history("u1")
    assert await undo_feedback(world.taste, "u1", less)
    assert (await steer.levels("u1")).artists == {"a1": 1.5}
    assert await steer.agent_history("u1") == prior
    assert await steer.undo_agent("u1", "agent") == 1
    assert not (await steer.levels("u1")).artists
    _, more = await song_feedback(world.taste, "u1", FIRST, "more")
    assert (await steer.levels("u1")).artists == {"a1": 1.5}
    _, hide = await song_feedback(world.taste, "u1", FIRST, "hide_artist")
    assert steer.hidden_now("u1").artists == {"a1"}
    assert not steer.hidden_now("u2")
    assert await undo_feedback(world.taste, "u1", hide)
    assert await undo_feedback(world.taste, "u1", more)
    assert not await steer.entries("u1")


async def test_forget_clears_snoozes_and_rejects_late_reactions(world: World) -> None:
    await song_feedback(world.taste, "u1", FIRST, "snooze")
    assert await world.taste.owners() == {"u1"}
    await world.taste.forget("u1")
    assert not world.steering.hidden_now("u1")
    assert not await world.steering.snoozes("u1")
    for action in ("love", "snooze", "boost"):
        with pytest.raises(SteeringError):
            await song_feedback(world.taste, "u1", FIRST, action)
    assert not await world.taste.owners()


async def test_removal_cancels_pending_alias_refresh(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _linked(world)
    await world.steering.snooze("u1", "s1", "Tides")

    async def delayed(*args: object) -> dict[str, float]:
        await world.taste.forget("u1")
        return {"s1": NOW + DAY}

    monkeypatch.setattr("shijhon.taste.temporary.deadlines", delayed)
    assert not await world.steering.refresh("u1")
    assert not world.steering.hidden_now("u1")

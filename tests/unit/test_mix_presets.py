"""Ready-made mixes, using only the disposable library and invented songs."""

from __future__ import annotations

import time
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from shijhon.playlists import candidates
from shijhon.playlists.discovery import discover, history_inputs
from shijhon.playlists.model import Definition, Track, music_key
from shijhon.playlists.presets import PRESETS, fits, preset_definition
from shijhon.playlists.refresh import completion
from shijhon.playlists.service import Playlists
from shijhon.taste.feedback import Learning
from shijhon.taste.ranking import rank
from shijhon.taste.steering import Hidden, Levels, Settings
from shijhon.taste.tuning import DAY
from tests.unit.test_discovery_ranking import song
from tests.unit.test_listening_sources import Navidrome, choose

pytest_plugins = ("tests.unit.test_discovery_candidates",)
pytestmark = pytest.mark.anyio


def test_preset_rules_round_trip_without_changing_custom_mix_hashes() -> None:
    assert set(PRESETS.values()) == {
        "Discover Weekly",
        "Daily Mix",
        "On Repeat",
        "Rediscover",
        "Hidden Gems",
    }
    for key, name in PRESETS.items():
        rules = preset_definition(key)
        assert rules.name == name and not rules.ai
        assert rules.interval == (1 if key in ("daily_mix", "on_repeat") else 7) * DAY
        assert Definition.model_validate_json(rules.model_dump_json()) == rules
    custom = Definition.model_validate({"name": "On Repeat"})
    assert not custom.preset and "preset" not in custom.model_dump()
    with pytest.raises(ValidationError):
        Definition.model_validate({"preset": "unknown"})
    with pytest.raises(ValidationError):
        Definition(preset="on_repeat", new_from_artists=True)
    with pytest.raises(ValidationError):
        Definition(preset="daily_mix", mode="prompt", brief="Soft songs", ai=True)


async def generate(music: Playlists, rules: Definition) -> dict[str, Any]:
    ident = await music.repo.create("owner", rules)
    mix = await music.repo.mix(ident, "owner")
    return await music.generate(await music.connection("owner"), mix)


async def test_on_repeat_counts_recent_logged_plays_and_honors_personal_controls(
    music: Playlists,
) -> None:
    now = time.time()
    native = Navidrome()
    native.play("Album a", "one", "Cloud Orchard", "Morning", 500, now - DAY)
    music.client.call = native  # type: ignore[method-assign]
    taste = music.taste
    assert taste
    taste.logs.played(
        "owner",
        "device",
        [
            ("one", now - DAY),
            ("one", now - 40 * DAY),
            ("three", now - 2 * DAY),
            ("three", now - 5 * DAY),
            ("five", now - 45 * DAY),
        ],
        "scrobble",
    )
    taste.logs.played("other", "player", [("six", now - DAY)], "scrobble")
    await taste.logs.flush()
    spec = preset_definition("on_repeat")
    data = await generate(music, spec)
    assert [s["id"] for s in data["selected"]] == ["three", "one"]
    assert data["eligible_count"] == 2
    assert not completion(data, spec, Settings())
    assert not native.calls
    ignored = Track.model_validate(data["selected"][0])
    await taste.exclusions.save("owner", "song", ignored.id, ignored.title, [ignored])
    data = await generate(music, spec)
    assert [s["id"] for s in data["selected"]] == ["one"]
    assert data["history_count"] == 3
    await taste.steering.steer("owner", "hide", "album", "a", source="dashboard")
    empty = await generate(music, spec)
    assert not empty["selected"] and completion(empty, spec, Settings())


async def test_rediscover_uses_the_most_recent_play_and_prefers_old_favorites(
    music: Playlists,
) -> None:
    now = time.time()
    taste = music.taste
    assert taste
    taste.logs.played(
        "owner",
        "device",
        [
            ("one", now - 100 * DAY),
            ("one", now - DAY),
            ("three", now - 130 * DAY),
            ("five", now - 99 * DAY),
        ],
        "scrobble",
    )
    await taste.logs.flush()
    spec = preset_definition("rediscover")
    data = await generate(music, spec)
    assert [s["id"] for s in data["selected"]] == ["three", "five"]
    assert "favorite" in data["selected"][0]["reason"]
    # A native listen after the last imported one also rules the song out.
    await taste.store.execute(
        "INSERT INTO collection_history(owner_id,library_id,track_key,added_at,played_at)"
        " VALUES('owner','1','k-three',0,?)",
        [now - 2 * DAY],
    )
    data = await generate(music, spec)
    assert [s["id"] for s in data["selected"]] == ["five"]
    await taste.steering.set_preferences(
        "owner",
        stop_learning=True,
        new_music="rolling",
        mix_percent=80,
        prompt_percent=90,
        agent_percent=90,
    )
    assert not (await generate(music, spec))["selected"]


async def test_daily_mix_excludes_yesterdays_publication_but_on_repeat_keeps_it(
    music: Playlists,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = time.time()
    latest = Track(id="one", artist="Cloud Orchard", title="Morning")
    prior = Track(id="three", artist="River Glass", title="Nightfall")
    plays = [{**latest.model_dump(), "at": now - 60}, {**prior.model_dump(), "at": now - 2 * DAY}]
    monkeypatch.setattr(music.history, "sync", AsyncMock(return_value=(plays, 0)))
    connection = await music.connection("owner")
    for key in ("daily_mix", "on_repeat"):
        rules = preset_definition(key)
        mix = await music.repo.create("owner", rules)
        run = await music.repo.enqueue(mix)
        await music.repo.update(run, "published", {"selected": [prior.model_dump()]})
        await music.repo.store.execute(
            "UPDATE playlist_runs SET created=? WHERE id=?", [now - DAY, run]
        )
        _, _, recent, repeats = await history_inputs(music, connection, rules, mix)
        if key == "daily_mix":
            assert recent == {latest.key} and repeats == {prior.key}
        else:
            assert not recent and not repeats


async def test_small_preset_does_not_lower_its_target_when_a_song_cannot_resolve(
    music: Playlists,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = time.time()
    plays = [
        {"artist": "Cloud Orchard", "title": "Morning", "at": now - DAY, "id": "one"},
        {"artist": "Ghost Market", "title": "Vanished", "at": now - 2 * DAY},
    ]
    monkeypatch.setattr(music.history, "sync", AsyncMock(return_value=(plays, 0)))
    monkeypatch.setattr(music.resolver, "resolve", AsyncMock(return_value=None))
    rules = preset_definition("on_repeat")
    data = await generate(music, rules)
    assert data["eligible_count"] == 2 and data["skipped"] == 1
    assert [s["id"] for s in data["selected"]] == ["one"]
    assert completion(data, rules, Settings())


async def test_weekly_daily_and_hidden_gems_draw_different_music_from_the_same_account(
    music: Playlists,
) -> None:
    await choose(music, tags_source="none", similar_source="navidrome")
    native = Navidrome()
    native.play("Album a", "one", "Cloud Orchard", "Morning", 8, time.time() - 3 * DAY)
    native.similar["one"] = [
        {"id": "new", "artist": "New Island", "title": "Cove"},
        {"id": "again", "artist": "Cloud Orchard", "title": "Morning"},
        {"id": "new2", "artist": "New Island", "title": "Surf"},
    ]
    music.client.call = native  # type: ignore[method-assign]
    weekly = await generate(music, preset_definition("discover_weekly"))
    assert [s["artist"] for s in weekly["selected"]] == ["New Island"]
    daily = await generate(music, preset_definition("daily_mix"))
    assert {"Cove", "Morning", "Midday"} <= {s["title"] for s in daily["selected"]}
    gems = await generate(music, preset_definition("hidden_gems"))
    assert {s["title"] for s in gems["selected"]} == {"Midday", "Nightfall", "Lanterns"}
    assert all(s["artist"] != "New Island" for s in gems["selected"])
    # An ignored play does not make the song permanently hidden from the listener.
    assert music.taste
    await music.taste.exclusions.save(
        "owner",
        "song",
        "one",
        "Morning",
        [Track(id="one", artist="Cloud Orchard", title="Morning")],
    )
    gems = await generate(music, preset_definition("hidden_gems"))
    assert "Midday" not in {s["title"] for s in gems["selected"]}
    assert not music.taste.steering.hidden_now("owner").hides(song="one")


def test_weekly_balances_fresh_leads_with_familiar_connections() -> None:
    rules = preset_definition("discover_weekly").model_copy(update={"count": 20})
    weekly = candidates.WeeklyArtists()
    weekly.remember("Cloud Orchard & Teal Pines")
    weekly.remember("River Glass")
    pool = []
    for i in range(24):
        fresh = song(i, artist=f"Island {i} & New Guest")
        guest = song(i + 100, artist=f"Forest {i} feat. River Glass")
        album = song(i + 200, artist=f"Hill {i}")
        album.album_played = True
        pool.extend([fresh, guest, album])
    pool.extend(
        [
            song(300, artist="Cloud Orchard"),
            song(301, artist="Cloud Orchard, New Guest"),
            song(302, artist="River Glass & New Guest"),
            song(303, artist="River Glass x Someone"),
        ]
    )
    for item in pool:
        weekly.classify(item)
    eligible = [item for item in pool if fits(rules, item)]
    assert eligible == pool[:-4]
    plan = rank(eligible, rules, Learning(), Levels(), Hidden(), exclude=set())
    assert len(plan.chosen) == 20
    assert sum(p.candidate.familiar_guest for p in plan.chosen) == 2
    assert sum(p.candidate.album_played for p in plan.chosen) == 1
    assert sum(p.group == "new" for p in plan.chosen) == 17


def test_weekly_shares_artist_limits_across_sources_and_dial_groups() -> None:
    rules = preset_definition("discover_weekly")
    pool = []
    for i in range(120):
        item = song(i, ("similar", "together", "library")[i % 3])
        item.new_artist = True
        item.album_played = i % 5 == 3
        item.familiar_guest = i % 5 == 4
        item.seed_artist = "cloud orchard" if i < 30 else f"seed {i}"
        item.listeners = 250_000 if 30 <= i < 60 else 500
        if i < 60:
            item.wanted["score"] = 100
            item.affinity = 5
        pool.append(item)
    plan = rank(pool, rules, Learning(), Levels(), Hidden(), exclude=set())
    assert len(plan.chosen) == 30
    assert sum(p.candidate.seed_artist == "cloud orchard" for p in plan.chosen) == 2
    assert sum(p.candidate.listeners == 250_000 for p in plan.chosen) == 1
    assert sum(p.group == "new" for p in plan.chosen) >= 25
    # A custom mix continues using the original evidence and source shares.
    custom = rules.model_copy(update={"preset": ""})
    ordinary = rank(pool, custom, Learning(), Levels(), Hidden(), exclude=set())
    assert sum(p.candidate.seed_artist == "cloud orchard" for p in ordinary.chosen) > 2


def test_weekly_prioritizes_smaller_audiences_without_treating_unknowns_as_obscure() -> None:
    rules = preset_definition("discover_weekly").model_copy(update={"count": 1})
    star, unknown, small = [song(i) for i in range(3)]
    star.listeners, star.popularity = 300_000, 1
    small.listeners, small.popularity = 500, 3000
    plan = rank([star, unknown, small], rules, Learning(), Levels(), Hidden(), exclude=set())
    assert plan.chosen[0].candidate is small
    assert plan.reserve[0].candidate is unknown
    assert plan.reserve[1].candidate is star
    ordinary = rank(
        [star, unknown, small], Definition(count=1), Learning(), Levels(), Hidden(), exclude=set()
    )
    assert ordinary.chosen[0].candidate is star


def test_weekly_uses_scarce_matches_without_relaxing_exclusions() -> None:
    rules = preset_definition("discover_weekly").model_copy(update={"count": 5})
    pool = [song(i) for i in range(6)]
    for item in pool:
        item.seed_artist = "one favorite"
        item.listeners = 200_000
    pool[-1].wanted["artist"] = pool[0].wanted["artist"]
    blocked = music_key(pool[1].wanted["artist"], pool[1].wanted["title"])
    plan = rank(pool, rules, Learning(), Levels(), Hidden(), exclude={blocked})
    assert len(plan.chosen) == len({p.artist for p in plan.chosen}) == 4
    assert blocked not in {p.key for p in plan.chosen}


def test_weekly_uses_indexed_leads_when_display_names_are_ambiguous() -> None:
    weekly = candidates.WeeklyArtists()
    weekly.indexed["played"] = (("old", "Cloud Orchard"),)
    weekly.remember("Cloud Orchard", "played")
    weekly.indexed["alias"] = (("old", "The Orchard"), ("fresh", "New Island"))
    assert weekly.familiar("The Orchard & New Island", "alias")
    weekly.indexed["s1"] = (("fresh", "New Island"), ("old", "The Orchard"))
    guest = song(1, native=True, artist="The Orchard & New Island")
    weekly.classify(guest)
    assert guest.new_artist and guest.familiar_guest and guest.weekly_lead == "new island"
    weekly.indexed["s2"] = (("band", "Cloud Orchard & The Valleys"),)
    band = song(2, native=True, artist="Cloud Orchard & The Valleys")
    weekly.classify(band)
    assert band.new_artist and not band.familiar_guest


async def test_weekly_checks_the_final_lead_and_refills_the_slot(
    music: Playlists, monkeypatch: pytest.MonkeyPatch
) -> None:
    await choose(music, tags_source="none", similar_source="navidrome")
    native = Navidrome()
    native.play("Album a", "one", "Cloud Orchard", "Morning", 8, time.time() - DAY)
    native.similar["one"] = [
        {"id": "bad", "artist": "Cloud Orchard & Island", "title": "Already known"},
        {"id": "one-new", "artist": "Fresh Duo", "title": "Different credit"},
        {"id": "two-new", "artist": "Island feat. Cloud Orchard", "title": "First"},
        {"id": "three-new", "artist": "Island & River Glass", "title": "Second"},
        {"id": "reserve", "artist": "Rainfall", "title": "Clear"},
    ]
    music.client.call = native  # type: ignore[method-assign]

    looked_up = []

    async def resolve(connection, wanted):
        looked_up.append(wanted["title"])
        assert wanted["title"] != "Already known"
        artist = wanted["artist"]
        if wanted["title"] == "Different credit":
            artist = "Cloud Orchard, Fresh Duo"
        return Track(id=wanted["title"], title=wanted["title"], artist=artist)

    monkeypatch.setattr(music.resolver, "resolve", resolve)
    rules = preset_definition("discover_weekly").model_copy(update={"count": 2})
    picks = (await generate(music, rules))["selected"]
    assert "Different credit" in looked_up
    assert len(picks) == 2
    assert {s["artist"].split()[0] for s in picks} == {"Island", "Rainfall"}


async def test_weekly_replacement_respects_the_other_picks_across_sources(
    music: Playlists,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rules = preset_definition("discover_weekly").model_copy(update={"count": 2})
    first, missing, repeat, alternative = [
        song(1, "similar", native=True),
        song(2),
        song(3, native=True),
        song(4, "similar", native=True),
    ]
    first.listeners = repeat.listeners = 250_000
    first.seed_artist = repeat.seed_artist = "cloudorchard"
    first.wanted["score"] = missing.wanted["score"] = 100
    pool = [first, missing, repeat, alternative]
    monkeypatch.setattr(candidates, "candidates", AsyncMock(return_value=pool))
    monkeypatch.setattr(music.resolver, "resolve", AsyncMock(return_value=None))
    selected, skipped = await discover(
        music, await music.connection("owner"), rules, [], recent=set(), repeats=set(), edits=None
    )
    assert skipped == 1
    assert [s.id for s in selected] == ["s1", "s4"]


async def test_weekly_uses_plays_beyond_the_candidate_limit_only_for_this_listener(
    music: Playlists, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(candidates, "LIBRARY_SONGS", 1)
    connection = await choose(music, tags_source="none")
    now = time.time()
    await music.repo.store.execute(
        "INSERT INTO collection_history(owner_id,library_id,track_key,added_at,played_at)"
        " VALUES('owner','1','k-one',0,?),('other','1','k-six',0,?)",
        [now, now],
    )
    weekly = candidates.WeeklyArtists()
    await candidates.candidates(
        music, connection, preset_definition("discover_weekly"), [], local=True, weekly=weekly
    )
    assert weekly.familiar("Cloud Orchard & River Glass", "")
    assert weekly.familiar("River Glass", "")
    assert not weekly.familiar("Other Account", "")
    assert not weekly.familiar("New Guest feat. Cloud Orchard", "")


@pytest.mark.parametrize("key", list(PRESETS))
def test_short_preset_threshold_is_fixed_before_resolution_and_never_relaxes_user_edits(
    key: str,
) -> None:
    spec = preset_definition(key)
    limited = key in ("on_repeat", "rediscover", "hidden_gems")
    data: dict[str, Any] = {"selected": [{}] * 8, "eligible_count": 10}
    assert completion(data, spec, Settings()) is not limited
    assert data["minimum"] == (8 if limited else 24)
    data["selected"].pop()
    assert completion(data, spec, Settings())
    edited = spec.model_copy(update={"count": 20})
    assert completion(data, edited, Settings())
    assert data["minimum"] == 16
    assert completion(data, Definition(), Settings())
    assert data["minimum"] == 24


async def test_preview_swap_fills_only_one_slot_and_excludes_kept_artists_and_recordings(
    music: Playlists,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = preset_definition("discover_weekly")
    kept = Track(id="kept", artist="River Glass", title="Tide", isrc="AAFFF0100123")
    pool = [
        song(0, artist="River Glass feat. Other"),
        song(1, native=True),
        song(2, native=True, tag="Jangle"),
        song(3),
        song(4),
        song(5),
    ]
    monkeypatch.setattr(candidates, "candidates", AsyncMock(return_value=pool))
    resolve = AsyncMock(
        side_effect=[
            Track(id="alias", artist="Other artist", title="Alternate title", isrc=kept.isrc),
            Track(id="fresh", artist="Sparrows", title="Flight"),
        ]
    )
    monkeypatch.setattr(music.resolver, "resolve", resolve)
    connection = await music.connection("owner")
    selected, _ = await discover(
        music,
        connection,
        spec,
        [],
        recent=set(),
        repeats=set(),
        edits=None,
        retained=[kept],
        exclude={"s1", "s2"},
    )
    assert [s.id for s in selected] == ["fresh"]
    assert [c.args[1]["title"] for c in resolve.await_args_list] == ["Embers 3", "Embers 4"]
    selected, _ = await discover(
        music,
        connection,
        spec,
        [],
        recent=set(),
        repeats=set(),
        edits=None,
        retained=[],
        exclude={"s1", music_key("River Glass feat. Other", "Embers 0")},
    )
    assert [s.id for s in selected] == ["s2"]


def test_changing_only_a_personal_mix_schedule_preserves_its_pool_size():
    from shijhon.playlists.presets import bounded, preset_definition

    for key in ("on_repeat", "rediscover", "hidden_gems"):
        rules = preset_definition(key).model_copy(
            update={"name": "By the lake", "review_before_publishing": True, "cadence": "manual"}
        )
        assert bounded(rules)
        assert not bounded(rules.model_copy(update={"count": 35}))

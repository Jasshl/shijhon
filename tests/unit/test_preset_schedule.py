"""A personal mix can start its schedule before it has any eligible songs."""

from __future__ import annotations

import time
from typing import Any
from unittest.mock import AsyncMock

import pytest

from shijhon.playlists import candidates
from shijhon.playlists.model import Definition, fingerprint
from shijhon.playlists.presets import preset_definition
from shijhon.playlists.service import Playlists
from tests.unit.test_listening_sources import Navidrome, choose

pytest_plugins = ("tests.unit.test_discovery_candidates",)
pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(
    ("preset", "reason"),
    [("on_repeat", "30 days"), ("rediscover", "90 days"), ("hidden_gems", "unheard")],
)
async def test_empty_first_run_starts_the_schedule_without_publishing(
    music: Playlists, monkeypatch: pytest.MonkeyPatch, preset: str, reason: str
) -> None:
    await choose(music, tags_source="none", similar_source="navidrome")
    music.client.call = Navidrome()  # type: ignore[method-assign]
    assert music.taste
    await music.taste.steering.steer("owner", "hide", "album", "b", source="dashboard")
    publish = AsyncMock()
    monkeypatch.setattr(music, "publish", publish)
    rules = preset_definition(preset)
    repo = music.repo
    before = time.time()
    mix = await repo.create_discovery("owner", "start-mix", rules, enable_after=True)
    await music.tick()
    (first,) = await repo.runs(mix)
    assert first["state"] == "postponed" and reason in first["error"]
    assert first["data"]["eligible_count"] == 0
    saved = await repo.mix(mix, "owner")
    assert saved["enabled"] and not saved["playlist_id"]
    assert before + rules.interval <= saved["due"] <= time.time() + rules.interval
    # No spin between scheduled checks. An empty later run leaves the last edition alone.
    await music.tick()
    assert len(await repo.runs(mix)) == 1
    previous = {"name": rules.name, "id": "native", "entry": [{"id": "previous"}]}
    monkeypatch.setattr(music.client, "playlist", AsyncMock(return_value=previous))
    await repo.store.execute(
        "UPDATE playlist_mixes SET due=0,playlist_id='native',published=? WHERE id=?",
        [fingerprint(previous), mix],
    )
    await music.tick()
    latest, _ = await repo.runs(mix)
    assert latest["state"] == "postponed" and latest["automatic"]
    saved = await repo.mix(mix, "owner")
    assert saved["enabled"] and saved["due"] > time.time()
    assert saved["playlist_id"] == "native" and saved["published"] == fingerprint(previous)
    publish.assert_not_awaited()


@pytest.mark.parametrize("preset", ["on_repeat", "rediscover", "hidden_gems"])
async def test_learning_off_explains_the_wait_without_changing_preferences_or_looking_up_music(
    music: Playlists, monkeypatch: pytest.MonkeyPatch, preset: str
) -> None:
    assert music.taste
    await music.taste.steering.set_preferences(
        "owner",
        stop_learning=True,
        new_music="rolling",
        mix_percent=80,
        prompt_percent=90,
        agent_percent=90,
    )
    lookup = AsyncMock(side_effect=AssertionError("unexpected suggestions"))
    monkeypatch.setattr(candidates, "candidates", lookup)
    mix = await music.repo.create_discovery(
        "owner", "start-mix", preset_definition(preset), enable_after=True
    )
    await music.tick()
    (held,) = await music.repo.runs(mix)
    assert held["state"] == "postponed" and "Stop learning from listening" in held["error"]
    assert (await music.preferences("owner")).stop_learning
    assert (await music.repo.mix(mix, "owner"))["enabled"]
    lookup.assert_not_awaited()


async def test_first_logged_song_can_publish_at_the_next_check(
    music: Playlists, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = music.repo
    mix = await repo.create_discovery(
        "owner", "start-mix", preset_definition("on_repeat"), enable_after=True
    )
    await music.tick()
    assert (await repo.runs(mix))[0]["state"] == "postponed"
    assert music.taste
    music.taste.logs.played("owner", "app", [("one", time.time() - 10)], "scrobble")
    await music.taste.logs.flush()

    async def publish(connection: Any, row: Any, ident: str, data: dict[str, Any]) -> None:
        assert [s["id"] for s in data["selected"]] == ["one"]
        await repo.update(ident, "published", data)

    monkeypatch.setattr(music, "publish", publish)
    await repo.store.execute("UPDATE playlist_mixes SET due=0 WHERE id=?", [mix])
    await music.tick()
    latest, _ = await repo.runs(mix)
    assert latest["state"] == "published" and latest["automatic"]


@pytest.mark.parametrize(
    "case", ["manual", "review", "paused", "custom", "edited", "miss", "incomplete"]
)
async def test_no_automatic_enable_or_review_bypass_for_other_shortfalls(
    music: Playlists, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    rules = preset_definition("on_repeat")
    if case == "review":
        rules = rules.model_copy(update={"review_before_publishing": True})
    elif case == "custom":
        rules = Definition()
    elif case == "edited":
        rules = rules.model_copy(update={"count": 12})
    repo = music.repo
    mix = await repo.create_discovery("owner", "start-mix", rules, enable_after=case != "manual")

    async def generate(connection: Any, row: Any) -> dict[str, Any]:
        if case == "paused":
            await repo.pause(mix)
        data = await music.freeze(
            rules, [], "", "", history_from=0, history_count=0, skipped=int(case == "miss")
        )
        data["eligible_count"] = int(case == "miss")
        data["history_complete"] = case != "incomplete"
        return data

    monkeypatch.setattr(music, "generate", generate)
    await music.tick()
    (run,) = await repo.runs(mix)
    assert run["state"] == "preview" and run["data"]["short"]
    assert not (await repo.mix(mix, "owner"))["enabled"]
    assert bool(run["data"].get("empty_reason")) == (case in ("review", "manual", "paused"))

"""Personal Discovery pages against two accounts on the demo library."""

from __future__ import annotations

import re
from unittest.mock import AsyncMock

import pytest

from shijhon.playlists.model import Track
from tests.acceptance.test_G_new_releases import (
    ADMIN_PASSWORD,
    ADMIN_USER,
    OTHER,
    PASSWORD,
    Scene,
)
from tests.acceptance.test_G_new_releases import (
    scene as scene,
)
from tests.harness.dashboard import Browser, forms
from tests.harness.fake_addon import FakeTrack


@pytest.fixture(scope="module")
def listeners(scene: Scene):
    mine, other = Browser(scene.world.server.base_url), Browser(scene.world.server.base_url)
    try:
        assert mine.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
        assert other.sign_in(OTHER, PASSWORD).status_code == 303
        yield mine, other
    finally:
        mine.close()
        other.close()


def test_personal_settings_and_agent_undo(scene: Scene, listeners):
    mine, other = listeners
    taste = scene.world.services.taste
    assert taste
    settings = "discovery/settings"
    initial = mine.get("discovery")
    assert initial.status_code == 200 and "Pick a few genres" in initial.text
    page = mine.get(settings)
    assert page.status_code == 200 and "play log" in page.text
    saved = mine.submit(
        settings,
        {"mix_percent": "67", "new_music": "weekly", "ratings": "false", "stop_learning": "true"},
    )
    assert saved.status_code == 303, saved.text
    assert mine.form(settings)["mix_percent"] == "67"
    assert other.form(settings)["mix_percent"] == "80"
    assert other.form(settings)["new_music"] == "rolling"
    refused = mine.submit(settings, {"agent_percent": "0", "mix_percent": "70"})
    assert "whole percentage" in refused.text and mine.form(settings)["mix_percent"] == "67"
    assert (
        mine.submit(
            settings,
            {
                "mix_percent": "80",
                "new_music": "rolling",
                "ratings": "true",
                "stop_learning": "false",
            },
        ).status_code
        == 303
    )
    csrf = mine.csrf()
    endpoint = "discovery/steer"
    assert (
        mine.post(endpoint, {"action": "boost", "kind": "genre", "name": "Mist Folk"}).status_code
        == 403
    )
    assert (
        mine.post(
            endpoint, {"csrf": csrf, "action": "boost", "kind": "genre", "name": "Mist Folk"}
        ).status_code
        == 303
    )
    assert "Mist Folk" in mine.get("discovery/taste").text
    assert "Mist Folk" not in other.get("discovery/taste").text
    entries = scene.call(lambda: taste.steering.entries(scene.owner))
    entry = next(e for e in entries if e.name == "Mist Folk")
    assert (
        mine.post(endpoint, {"csrf": csrf, "action": "undo", "entry": str(entry.id)}).status_code
        == 303
    )
    assert "Mist Folk" not in mine.get("discovery/taste").text

    async def choices():
        await taste.store.execute(
            "INSERT INTO playlist_agent_tokens(id, owner, library, name, scopes, created)"
            " VALUES ('test-remix', ?, '1', 'A test agent', '[\"steer\"]', 1)",
            [scene.owner],
        )
        await taste.steering.agent_changes(
            scene.owner,
            "test-remix",
            [
                {
                    "action": "hide",
                    "kind": "song",
                    "item_id": "s1",
                    "name": "Another tree",
                    "note": "So many plays",
                },
                {"action": "boost", "kind": "genre", "item_id": "Mist Folk", "name": "Mist Folk"},
            ],
            idempotency_key="agent-choice",
        )
        return await taste.steering.agent_history(scene.owner)

    changes = scene.call(choices)
    page = mine.get("discovery/taste").text
    assert "So many plays" in page and "Undo everything from this agent" in page
    assert "Another tree" not in other.get("discovery/taste").text
    undo = {"agent": "test-remix", "action": "undo_agent"}
    assert other.post(endpoint, {"csrf": other.csrf(), **undo}).status_code == 303
    assert scene.call(lambda: taste.steering.agent_history(scene.owner)) == changes
    assert (
        mine.post(endpoint, {"csrf": csrf, **undo, "change": str(changes[0]["id"])}).status_code
        == 303
    )
    assert len(scene.call(lambda: taste.steering.agent_history(scene.owner))) == 1
    assert mine.post(endpoint, {"csrf": csrf, **undo}).status_code == 303
    assert not scene.call(lambda: taste.steering.agent_history(scene.owner))


def test_tune_reactions_and_audio_belong_to_one_session(scene: Scene, listeners, monkeypatch):
    mine, other = listeners
    taste = scene.world.services.taste
    assert taste
    app = scene.app()
    try:
        songs = app.ok("search3", {"query": "Low Fences", "artistCount": 0})["searchResult3"][
            "song"
        ]
    finally:
        app.close()
    item = songs[0]
    picks = [
        Track(id=item["id"], artist=item["artist"], title=item["title"]),
        Track(id="sh.tr.demo.900000119", artist="Invented Guest feat. Winter", title="Breeze"),
        Track(id="sh.tr.demo.900000120", artist="Invented Guest", title="Reckoning"),
    ]
    suggest = AsyncMock(return_value=picks)
    monkeypatch.setattr("shijhon.playlists.discovery.suggestions", suggest)
    before = scene.world.placeholder_rows()

    def plays():
        return scene.call(
            lambda: taste.store.fetchall(
                "SELECT song_id, played_at FROM taste_plays WHERE owner_id=?", [scene.owner]
            )
        )

    history = plays()
    start = mine.submit("discovery/tune", {"action": "start"})
    assert start.status_code == 303, start.text
    url = start.headers["location"]
    page = mine.get(url)
    assert page.status_code == 200 and "Low Fences" in page.text
    audio = re.search(r'<audio [^>]+src="([^"]+)"', page.text)
    assert audio
    path = audio[1]
    assert other.get(path).status_code == 404
    assert "Low Fences" not in other.get(url).text
    probe = mine.get(path, headers={"Range": "bytes=0-1"})
    assert probe.status_code == 206 and len(probe.content) == 2
    played = mine.get(path)
    assert played.content[:2] == probe.content
    assert probe.headers["content-range"] == f"bytes 0-1/{len(played.content)}"
    assert played.status_code == 200 and played.headers["content-type"].startswith("audio/")
    assert played.content
    alternate = mine.get(path + "?format=mp3")
    assert alternate.status_code == 200 and alternate.headers["content-type"] == "audio/mpeg"
    form = forms(page.text)["/shijhon/discovery/tune"]
    assert mine.post("discovery/tune", {**form, "action": "skip"}).status_code == 303
    assert mine.get(path).status_code == 404
    assert mine.get(path + "?format=mp3").status_code == 404
    assert not any(
        e.item_id == item["id"] for e in scene.call(lambda: taste.steering.entries(scene.owner))
    )
    second = mine.get(url)
    form = forms(second.text)["/shijhon/discovery/tune"]
    assert "Breeze" in second.text
    # The catalog route has a real audio source. Opening it must not materialize
    # an album or report a play, even when the browser asks for the whole song.
    source = scene.world.addon("Preview source")
    scene.world.add_source(source)
    source.add(
        FakeTrack(
            isrc="ZZSHJ0000073", audio=scene.world.audio("tune", "mp3"), content_type="audio/mpeg"
        )
    )
    clip = re.search(r'<audio [^>]+src="([^"]+)"', second.text)
    assert clip
    catalog = mine.get(clip[1])
    assert catalog.status_code == 200 and catalog.content
    assert catalog.headers["content-type"] == "audio/mpeg"
    assert mine.post("discovery/tune", {**form, "action": "love"}).status_code == 303
    loved = next(
        e
        for e in scene.call(lambda: taste.steering.entries(scene.owner))
        if e.item_id == picks[1].id
    )
    assert loved.artist_id == "name:inventedguest" and loved.track == picks[1]
    assert "Breeze" in mine.get("discovery/taste").text
    third = forms(mine.get(url).text)["/shijhon/discovery/tune"]
    assert mine.post("discovery/tune", {**third, "action": "not_for_me"}).status_code == 303
    assert picks[2].id in taste.steering.hidden_now(scene.owner).songs
    hidden = next(
        e
        for e in scene.call(lambda: taste.steering.entries(scene.owner))
        if e.item_id == picks[2].id
    )
    assert hidden.artist_id == loved.artist_id
    assert "Reckoning" in mine.get("discovery/taste").text
    assert (
        mine.post(
            "discovery/steer", {"csrf": mine.csrf(), "action": "undo", "entry": str(hidden.id)}
        ).status_code
        == 303
    )
    assert picks[2].id not in taste.steering.hidden_now(scene.owner).songs
    assert scene.world.placeholder_rows() == before
    assert history == plays()

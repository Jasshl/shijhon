"""One-click Undo on Tune cards, including the last one in a set."""

from __future__ import annotations

import re
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from shijhon.dashboard.discovery import song_feedback
from shijhon.playlists.model import Track
from tests.acceptance.test_discovery_pages import listeners as listeners
from tests.acceptance.test_discovery_pages import scene as scene
from tests.harness.dashboard import forms


def test_tune_keeps_an_active_set_through_five_whole_songs(scene, listeners, monkeypatch):
    mine, other = listeners
    clock = 0
    monkeypatch.setattr(
        "shijhon.dashboard.discovery.time", SimpleNamespace(monotonic=lambda: clock)
    )
    client = scene.app()
    try:
        song = client.ok("search3", {"query": "Low Fences"})["searchResult3"]["song"][0]
    finally:
        client.close()
    pick = Track(id=song["id"], artist=song["artist"], title=song["title"], duration=240)
    monkeypatch.setattr(
        "shijhon.playlists.discovery.suggestions", AsyncMock(return_value=[pick] * 5)
    )
    path = "discovery/tune"
    url = mine.submit(path, {"action": "start"}).headers["location"]
    for index in range(5):
        page = mine.get(url).text
        form = forms(page)["/shijhon/discovery/tune"]
        assert form["index"] == str(index)
        if index == 4:
            break
        clock += 240
        assert mine.post(path, {**form, "action": "skip"}).status_code == 303
    audio = re.search(r'<audio [^>]+src="([^"]+)"', page)
    assert audio and f'src="{audio[1]}?format=mp3"' in page
    clock += 830
    assert mine.get(audio[1], headers={"Range": "bytes=0-1"}).status_code == 206
    clock += 180
    assert mine.get(audio[1], headers={"Range": "bytes=-1024"}).status_code == 206
    clock += 1000
    assert other.get(audio[1]).status_code == 404
    clock += 150
    assert mine.get(audio[1]).status_code == 404
    assert "set has expired" in mine.get(url).text


def test_tune_undo_returns_to_the_previous_card_only_once(scene, listeners, monkeypatch):
    mine, other = listeners
    taste = scene.world.services.taste
    first = Track(id="sh.tr.demo.900000119", title="Breeze", artist="Mira Quill", album="Surf")
    second = Track(id="sh.tr.demo.900000120", title="Tides", artist="Tobin Vale")
    monkeypatch.setattr(
        "shijhon.playlists.discovery.suggestions", AsyncMock(return_value=[first, second])
    )
    path = "discovery/tune"
    started = mine.submit(path, {"action": "start"})
    url = started.headers["location"]

    def current():
        return forms(mine.get(url).text)["/shijhon/discovery/tune"]

    assert "artist=Mira%20Quill&amp;song=Breeze&amp;album=Surf#new-mix" in mine.get(url).text
    original = current()
    assert mine.post(path, {**original, "action": "skip"}).status_code == 303
    undo = {**current(), "action": "undo"}
    assert "Skipped" in mine.get(url).text
    assert mine.post(path, undo).status_code == 303
    assert current()["index"] == "0"
    assert "card has changed" in mine.post(path, {**original, "action": "love"}).text
    assert mine.post(path, {**current(), "action": "love"}).status_code == 303
    assert "card has changed" in mine.post(path, undo).text
    loved = mine.get("discovery/taste").text
    assert "Breeze" in loved
    preview = re.search(r'data-song-preview href="([^"]+)" aria-label="Play Breeze ', loved)
    assert preview and "Breeze" in mine.get(preview[1]).text
    assert other.get(preview[1]).status_code == 404
    undo = {**current(), "action": "undo"}
    rejected = other.post(path, {**undo, "csrf": other.csrf()})
    assert "Start another set" in rejected.text and "Breeze" not in rejected.text
    assert "Breeze" in mine.get("discovery/taste").text
    assert mine.post(path, undo).status_code == 303
    assert "Breeze" not in mine.get("discovery/taste").text
    assert mine.post(path, {**current(), "action": "skip"}).status_code == 303
    assert mine.post(path, {**current(), "action": "not_for_me"}).status_code == 303
    assert second.id in taste.steering.hidden_now(scene.owner).songs
    assert 'aria-label="Play Tides by Tobin Vale"' in mine.get("discovery/taste").text
    end = mine.get(url).text
    assert "Try another set" in end and 'value="undo"' in end
    assert mine.post(path, {**current(), "action": "undo"}).status_code == 303
    assert current()["index"] == "1"
    assert second.id not in taste.steering.hidden_now(scene.owner).songs


def test_taste_lists_only_this_listeners_temporary_hides(scene, listeners):
    mine, other = listeners
    taste = scene.world.services.taste
    hide = scene.call(lambda: taste.steering.snooze(scene.owner, "s1", "Sunset Sketch"))
    page = mine.get("discovery/taste").text
    assert "Sunset Sketch" in page and "Hidden until" in page
    assert "Play Sunset Sketch" not in page
    assert "Exclude from my taste" in page
    assert "Sunset Sketch" not in other.get("discovery/taste").text
    undo = {"entry": str(hide), "action": "unsnooze"}
    assert other.post("discovery/steer", {**undo, "csrf": other.csrf()}).status_code == 303
    assert taste.steering.hidden_now(scene.owner).hides("s1")
    assert mine.post("discovery/steer", {**undo, "csrf": mine.csrf()}).status_code == 303
    assert not taste.steering.hidden_now(scene.owner).hides("s1")
    assert "Sunset Sketch" not in mine.get("discovery/taste").text


def test_taste_previews_indexed_skips_and_catalog_hides_only_for_the_listener(scene, listeners):
    mine, other = listeners
    taste = scene.world.services.taste

    async def prepare():
        row = await taste.store.fetchone(
            "SELECT song_id FROM collection_tracks WHERE library_id=?"
            " AND title='Low Fences' AND present=1 LIMIT 1",
            [taste.profiles.library_id],
        )
        assert row
        await taste.store.execute(
            "INSERT INTO taste_skips(owner_id, app, started_at, song_id, kind, listened)"
            " VALUES (?, 'demo', ?, ?, 'definite', 9)",
            [scene.owner, time.time(), row[0]],
        )
        for action, title in (("snooze", "Summer"), ("hide_song", "Winter")):
            track = Track(id=f"sh.tr.demo.{title}", title=title, artist="Mira Quill")
            await song_feedback(taste, scene.owner, track, action)

    scene.call(prepare)
    page = mine.get("discovery/taste").text
    assert "Skipped after 9 seconds" in page
    for title in ("Low Fences", "Summer", "Winter"):
        preview = re.search(rf'data-song-preview href="([^"]+)" aria-label="Play {title} ', page)
        assert preview and title in mine.get(preview[1]).text
        assert other.get(preview[1]).status_code == 404

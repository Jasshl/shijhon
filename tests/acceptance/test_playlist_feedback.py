"""Feedback for a reviewed import, including native edits and repeated songs."""

from __future__ import annotations

import time
from typing import Any

import pytest

from shijhon.playlists.model import PlaylistError
from shijhon.taste.feedback import playlist_feedback
from tests.acceptance.test_R_playlist_imports import submit
from tests.acceptance.test_R_playlist_imports import world as world
from tests.acceptance.test_R_playlists import connected_admin, wait_state
from tests.harness.dashboard import Browser
from tests.harness.delivery import DeliveryWorld


def test_feedback_current_edits_replays_and_private_ratings(
    world: tuple[DeliveryWorld, Browser],
) -> None:
    w, browser = world
    service, taste = w.services.playlists, w.services.taste
    assert service and taste
    connection = w.server.call(lambda: connected_admin(service))
    owner = connection.user_id
    request, run = submit(
        world,
        csv=(
            "artist,title,duration_ms\n"
            "Glass Orchard,First Light,\n"
            "Glass Orchard,Harbor (Live),\n"
            "Tideline,Same Song,3000\n"
            "Tideline,Same Song,12000\n"
            "Glass Orchard,Harbor (Live),\n"
        ),
    )

    def feedback(**kwargs: Any) -> dict[str, Any]:
        return w.server.call(lambda: playlist_feedback(service, connection, request, **kwargs))

    with pytest.raises(PlaylistError, match="no publication"):
        feedback()
    before = time.time()
    assert browser.submit(f"playlists/import/{request}", {"action": "publish"}).status_code == 303
    result = wait_state(w, run, ("published", "failed", "uncertain"))
    assert result["state"] == "published", result["error"]
    first, second, third, fourth, repeated = result["data"]["native_ids"]
    assert second == repeated
    published = feedback()
    assert not published["listened"] and published["published_at"] >= before
    assert published["songs"] == 5 and published["removed"] == 0
    # Another account cannot read even publication metadata by guessing this ID.
    other = connection.model_copy(update={"user_id": "someone_else"})
    with pytest.raises(PlaylistError, match="unavailable"):
        w.server.call(lambda: playlist_feedback(service, other, request))
    app = w.client()
    try:
        app.ok("scrobble", {"id": first, "time": str(int((before - 60) * 1000))})
        app.ok("scrobble", {"id": first})
        app.ok("scrobble", {"id": first})
        app.ok("star", {"id": first})
        app.ok("setRating", {"id": first, "rating": "5"})
        app.ok("setRating", {"id": second, "rating": "1"})
        app.ok("scrobble", {"id": fourth, "submission": "false"})
    finally:
        app.close()

    async def evidence() -> None:
        await taste.logs.flush()
        async with taste.store.transaction() as db:
            await db.executemany(
                "INSERT INTO taste_skips(owner_id, app, started_at, song_id, kind, listened)"
                " VALUES (?, 'Tempo', ?, ?, ?, ?)",
                [
                    (owner, published["published_at"], second, "probable", 31),
                    (owner, time.time(), third, "definite", 2),
                ],
            )
        await service.client.call(
            connection,
            "updatePlaylist",
            [("playlistId", published["playlist_id"]), ("songIndexToRemove", "4")],
        )

    w.server.call(evidence)
    after = feedback()
    assert after["songs"] == 5 and after["removed"] == 1
    assert after["played"] == 1 and after["favorited"] == 1
    assert after["skipped"] == 1 and after["maybe_skipped"] == 2
    assert after["listened"] and after["started"] == 5
    assert [t["outcome"] for t in after["tracks"]] == [
        "played",
        "maybe_skipped",
        "skipped",
        "started",
        "removed",
    ]
    assert after["tracks"][0]["plays"] == 2
    assert after["tracks"][0]["last_played"] >= before
    assert after["tracks"][1]["hidden"]
    assert all("rating" not in t and "userRating" not in t for t in after["tracks"])
    granted = feedback(read_ratings=True, limit=2)
    assert [t["rating"] for t in granted["tracks"]] == [5, 1]
    assert granted["has_more"]
    assert feedback(offset=3, limit=2)["tracks"] == after["tracks"][3:]
    # The last copy of a song has now left the playlist but remains in the library.
    w.server.call(
        lambda: service.client.call(
            connection,
            "updatePlaylist",
            [("playlistId", published["playlist_id"]), ("songIndexToRemove", "0")],
        )
    )
    gone = feedback(read_ratings=True)["tracks"][0]
    assert gone["outcome"] == "removed" and gone["available"] and gone["plays"] == 2
    assert gone["favorited"] and gone["rating"] == 5
    w.server.call(
        lambda: taste.steering.set_preferences(
            owner,
            stop_learning=True,
            new_music="rolling",
            mix_percent=80,
            prompt_percent=90,
            agent_percent=90,
        )
    )
    paused = feedback()
    assert not paused["listened"] and paused["played"] == 0 and paused["removed"] == 2
    assert paused["tracks"][0]["plays"] == 0 and paused["tracks"][0]["last_played"] is None

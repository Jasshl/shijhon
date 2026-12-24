"""One real playlist and both kinds of play report through the app proxy."""

from __future__ import annotations

from tests.acceptance.test_taste_logs import APP, rows, taste_of
from tests.acceptance.test_taste_logs import world as world
from tests.harness.dashboard import Browser, forms
from tests.harness.delivery import DeliveryWorld
from tests.harness.navidrome import ADMIN_PASSWORD, ADMIN_USER


def test_playlist_exclusions_apply_to_the_snapshot_and_leave_play_counts_intact(
    world: tuple[DeliveryWorld, str, list[str]],
) -> None:
    w, owner, (first, second) = world
    native = w.nd.client()
    app = w.client(client=APP)
    playlist = native.ok("createPlaylist", {"name": "Evening focus", "songId": first})["playlist"]
    browser = Browser(w.server.base_url)
    taste = taste_of(w)
    page = "discovery/exclusions"

    async def counted() -> int:
        assert taste.profiles.account
        profile = await taste.profiles.compute(owner, await taste.profiles.account(owner))
        return sum(a.play_count for a in profile.values())

    def form() -> dict[str, str]:
        answer = browser.get(page)
        assert answer.status_code == 200 and "Evening focus" in answer.text
        return forms(answer.text)[f"{browser.path}/{page}"]

    try:
        assert browser.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
        assert browser.post(page, {"action": "playlist", "item": playlist["id"]}).status_code == 403
        assert "Low Tide" in browser.get(page + "?q=Low+Tide").text
        assert (
            browser.post(page, {**form(), "action": "playlist", "item": playlist["id"]}).status_code
            == 303
        )
        saved = form()
        assert saved.get("token")
        native.ok("updatePlaylist", {"playlistId": playlist["id"], "songIdToAdd": second})
        app.ok("scrobble", {"id": first, "submission": "true"})
        app.ok(
            "reportPlayback",
            {
                "mediaId": second,
                "mediaType": "song",
                "state": "stopped",
                "positionMs": "999999",
            },
        )
        plays = rows(w, "SELECT song_id,via FROM taste_plays WHERE owner_id=?", owner)
        assert set(plays) == {(first, "scrobble"), (second, "report")}
        # Both songs stay in Recently played, including the excluded one. These
        # are listening records, so neither has a recommendation reason.
        home = browser.get("home")
        assert home.status_code == 200 and "Recently played" in home.text
        recent = home.text.split('id="recent-title"', 1)[1].split("</section>", 1)[0]
        assert "Low Tide" in recent and "Far Shore" in recent
        assert 'data-reaction="exclude"' in recent
        assert w.server.call(counted) == 1
        assert browser.post(page, {**saved, "action": "refresh"}).status_code == 303
        assert w.server.call(counted) == 0
        assert browser.post(page, {**form(), "action": "undo"}).status_code == 303
        assert w.server.call(counted) == 2
        assert all(
            native.ok("getSong", {"id": s})["song"]["playCount"] == 1 for s in (first, second)
        )
        assert native.ok("getPlaylist", {"id": playlist["id"]})["playlist"]["songCount"] == 2
    finally:
        browser.close()

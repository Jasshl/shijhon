"""Publish the edited preview over an existing disposable Navidrome playlist."""

from typing import Any

from tests.acceptance.test_R_playlists import admin as admin
from tests.acceptance.test_R_playlists import connected_admin, exposures, wait_state
from tests.acceptance.test_R_playlists import world as world
from tests.harness.dashboard import Browser, forms
from tests.harness.delivery import DeliveryWorld


def test_swap_changes_exactly_one_song_and_only_on_publication(
    world: DeliveryWorld, admin: Browser
) -> None:
    service = world.services.playlists
    assert service
    result = admin.submit(
        "playlists",
        {
            "name": "Morning Drift",
            "count": "2",
            "unfamiliar_percent": "100",
            "max_per_artist": "2",
            "exclude_days": "0",
            "repeat_days": "0",
            "refresh": "manual",
        },
    )
    assert result.status_code == 303, result.text
    path = result.headers["location"]
    mix = path.rsplit("/", 1)[1]
    action = f"{path}/action"

    def latest() -> dict[str, Any]:
        return world.server.call(lambda: service.repo.runs(mix))[0]

    first = wait_state(world, latest()["id"], ("published", "failed", "uncertain"))
    assert first["state"] == "published", first
    owner = world.server.call(lambda: connected_admin(service))
    native = world.server.call(lambda: service.repo.mix(mix, owner.user_id))["playlist_id"]

    def listed() -> list[str]:
        saved = world.server.call(lambda: service.client.playlist(owner, native))
        return [s["id"] for s in saved["entry"]]

    before = listed()
    csrf = admin.csrf()
    assert admin.post(action, {"csrf": csrf, "action": "preview"}).status_code == 303
    review = wait_state(world, latest()["id"], ("preview", "failed"))
    assert review["state"] == "preview"
    initial = review["data"]["selected"]
    base = {"csrf": csrf, "run": review["id"]}
    assert admin.post(action, {**base, "action": "remove", "position": "0"}).status_code == 303
    assert latest()["data"]["selected"] == initial[1:]
    fields = forms(admin.get(path).text)[action]
    assert fields["revision"] and fields["token"]
    swapped = admin.post(action, {**fields, **base, "action": "replace"})
    assert swapped.status_code == 303, swapped.text
    revised = latest()["data"]
    assert len(revised["selected"]) == 2 and revised["selected"][1] == initial[1]
    assert revised["selected"][0]["title"] not in {s["title"] for s in initial}
    assert listed() == before and not exposures(world, review["id"])
    stale = admin.post(action, {**base, "action": "publish"})
    assert "preview changed" in stale.text and latest()["state"] == "preview"
    approved = admin.post(
        action, {**base, "action": "publish", "revision": revised["preview_revision"]}
    )
    assert approved.status_code == 303, approved.text
    final = wait_state(world, review["id"], ("published", "failed", "uncertain"))
    assert final["state"] == "published", final
    assert final["data"]["selected"] == revised["selected"]
    assert not any(key.startswith("preview_") for key in final["data"])
    assert listed() == final["data"]["native_ids"]
    assert [row[1] for row in exposures(world, review["id"])] == listed()
    assert world.server.call(lambda: service.repo.run(first["id"])) == first

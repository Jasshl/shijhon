"""Both editions of New from your artists, through the publisher and Navidrome."""

from typing import Any
from unittest.mock import patch

import pytest

from shijhon.playlists.model import Definition, PlaylistError
from tests.acceptance.test_G_new_releases import Scene, scene_of
from tests.conftest import NavidromeFactory
from tests.harness.dashboard import sign_in_once
from tests.harness.navidrome import ADMIN_PASSWORD, ADMIN_USER


def test_new_releases_keep_one_playlist_for_weekly_and_rolling_editions(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> None:
    with scene_of(navidrome_factory, tmp_path_factory, "release-mix") as scene:
        sign_in_once(scene.world.server.base_url, ADMIN_USER, ADMIN_PASSWORD)
        scene.call(lambda: editions(scene))


async def editions(scene: Scene) -> None:
    owner = scene.owner
    service = scene.world.services.playlists
    assert service and service.taste
    taste = service.taste
    connection = await service.connection(owner)
    spec = Definition(name="New from your artists", new_from_artists=True, cadence="daily")
    mix = await service.repo.create(owner, spec)

    async def run() -> dict[str, Any]:
        async with service.changes:
            ident = await service.repo.enqueue(mix)
        await service.process(ident)
        result = await service.repo.run(ident)
        assert not result["data"].get("short")
        return result

    async def choose(edition: str) -> None:
        async with service.changes:
            await service.check_new_music(owner, edition)
            await taste.steering.set_preferences(
                owner,
                stop_learning=False,
                new_music=edition,
                mix_percent=80,
                prompt_percent=90,
                agent_percent=90,
            )
        rules = Definition.model_validate_json((await service.repo.mix(mix, owner))["definition"])
        assert rules.cadence == ("daily" if edition == "rolling" else "weekly")

    first = await run()
    assert first["state"] == "published", first
    playlist = (await service.repo.mix(mix, owner))["playlist_id"]
    assert playlist
    original = first["data"]["native_ids"]
    assert 0 < len(original) <= 2
    assert len({s["release"] for s in first["data"]["selected"]}) == len(original)
    await choose("weekly")
    for song in original:
        await service.client.call(connection, "scrobble", [("id", song)])
        taste.logs.played(owner, "Test", [(song, taste.logs.clock())], "scrobble")
    await taste.logs.flush()
    weekly = await run()
    assert weekly["state"] == "published", weekly
    assert weekly["data"]["native_ids"] == original
    await choose("rolling")
    call = service.client.call
    removals = 0

    async def lost_reply(auth: Any, method: str, params: Any = ()) -> dict[str, Any]:
        nonlocal removals
        result = await call(auth, method, params)
        if method == "updatePlaylist" and any(k == "songIndexToRemove" for k, _ in params):
            removals += 1
            raise PlaylistError("Lost the reply after the native update.")
        return result

    # No other eligible release remains to take a played song's place.
    releases = service.new_releases
    assert releases
    used = {s["release"] for s in weekly["data"]["selected"]}
    only_played = tuple(a for a in await releases.releases(owner) if str(a.ref) in used)
    assert only_played
    with (
        patch.object(releases, "releases", return_value=only_played),
        patch.object(service.client, "call", side_effect=lost_reply),
    ):
        rolling = await run()
        assert rolling["state"] == "uncertain" and rolling["data"]["clear_inbox"], rolling
        ident = rolling["id"]
        await service.repo.update(ident, "publishing", rolling["data"])
        await service.process(ident)
        rolling = await service.repo.run(ident)
        assert removals == 1
    assert rolling["state"] == "published", rolling
    assert not set(original).intersection(rolling["data"]["native_ids"])
    assert (await service.repo.mix(mix, owner))["playlist_id"] == playlist
    native = await service.client.playlist(connection, playlist)
    assert [song["id"] for song in native.get("entry", [])] == rolling["data"]["native_ids"]

"""When to keep the previous edition or ask for approval, including after a restart."""

import hashlib
import json
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from shijhon.catalog.base import CatalogError
from shijhon.catalog.model import CatalogRef, CatalogRelease, CatalogTrack, ReleaseKind
from shijhon.playlists.discovery_cache import DiscoveryCache, key
from shijhon.playlists.model import Definition, PlaylistError, Track
from shijhon.playlists.refresh import completion, release_pick
from shijhon.playlists.requests import PlaylistRequest
from shijhon.taste.steering import Settings
from tests.unit.test_playlist_requests import service_at

pytestmark = pytest.mark.anyio


async def test_release_pick_keeps_the_same_song_after_popularity_changes(tmp_path: Path) -> None:
    async with service_at(tmp_path / "db") as service:
        cache = DiscoveryCache(service.repo.store, local=True)
        tracks = tuple(
            CatalogTrack(CatalogRef("demo", str(i)), title, "Meadow", 180000)
            for i, title in enumerate(("Sun", "Low Tide"))
        )
        album = CatalogRelease(
            CatalogRef("demo", "days"), "Days", "Meadow", ReleaseKind.ALBUM, None, tracks
        )
        cache.keep(key("popularity", "Meadow", "Low Tide"), 30, 7)
        assert await release_pick(cache, album) == tracks[1]
        cache.keep(key("popularity", "Meadow", "Sun"), 40, 7)
        await cache.flush()
        assert (
            await release_pick(DiscoveryCache(service.repo.store, local=True), album) == tracks[1]
        )


async def test_discovery_retry_preserves_previous_dial_only_for_legacy_keys(tmp_path: Path) -> None:
    async with service_at(tmp_path / "db") as service:
        repo = service.repo
        spec = Definition(unfamiliar_percent=70)
        ident = await repo.create_discovery("owner", "old-default", spec)
        values = spec.model_dump(
            exclude={"new_from_artists", "seed_artists", "seed_songs", "exclude_genres"}
        )
        old = json.dumps([values, False], sort_keys=True)
        await repo.store.execute(
            "UPDATE playlist_discovery_requests SET input_hash=? WHERE id=?",
            [hashlib.sha256(old.encode()).hexdigest(), ident],
        )
        assert (
            await repo.create_discovery("owner", "old-default", Definition(), default_dial=True)
            == ident
        )
        with pytest.raises(PlaylistError):
            await repo.create_discovery("owner", "old-default", Definition())
        await repo.create_discovery("owner", "new-default", spec)
        with pytest.raises(PlaylistError):
            await repo.create_discovery("owner", "new-default", Definition(), default_dial=True)


def test_completion_uses_the_requested_target_and_rounds_up_by_kind() -> None:
    automatic = Definition(count=11)
    prompt = PlaylistRequest(prompt="Days in the hills", count=11).definition()
    tracks = PlaylistRequest(tracks=[{"artist": "New Mist", "title": "A day away"}]).definition()
    for spec, percent, minimum in ((automatic, 80, 9), (prompt, 90, 10), (tracks, 90, 10)):
        data = {"target_count": 11, "selected": [None] * (minimum - 1)}
        assert completion(data, spec, Settings())
        assert (data["done_percent"], data["minimum"]) == (percent, minimum)
        data["selected"].append(None)
        assert not completion(data, spec, Settings())
    assert not completion({"selected": []}, Definition(new_from_artists=True), Settings())
    assert not completion({"selected": [None]}, automatic, Settings(mix_percent=9))


def test_only_offer_a_change_that_actually_excluded_songs() -> None:
    data = {"selected": [], "excluded": {"max_per_artist": 2, "repeat_days": 3}}
    assert completion(data, Definition(), Settings())
    assert data["loosen"] == "Repeat this mix's songs after 14 days"
    data["excluded"] = {}
    assert completion(data, Definition(), Settings())
    assert "loosen" not in data


async def test_catalog_backoff_does_not_spin_pause_or_publish_a_short_mix(tmp_path: Path) -> None:
    async with service_at(tmp_path / "db") as service:
        repo = service.repo
        spec = Definition(count=2)
        mix = await repo.create("owner", spec)
        await repo.store.execute("UPDATE playlist_mixes SET enabled=1,due=0 WHERE id=?", [mix])
        service.generate = AsyncMock(
            side_effect=CatalogError("rate_limited", "wait", retry_after=90)
        )
        await service.tick()
        (held,) = await repo.runs(mix)
        assert held["state"] == "queued" and not held["error"]
        assert held["data"]["retry_at"] > time.time() + 80
        await service.tick()
        assert service.generate.await_count == 1
        assert (await repo.mix(mix, "owner"))["enabled"]
        # The catalog has answered. This time one of two songs fit.
        song = Track(id="1", title="Low Sun", artist="Meadow")
        data = await service.freeze(
            spec, [song], "", "", history_from=0, history_count=0, skipped=1
        )
        data["excluded"] = {"max_per_artist": 1}
        service.generate = AsyncMock(return_value=data)
        service.publish = AsyncMock()
        await repo.update(held["id"], "queued", {**held["data"], "retry_at": 0})
        await service.tick()
        preview = await repo.run(held["id"])
        assert preview["state"] == "preview"
        assert preview["data"]["short"] and preview["data"]["minimum"] == 2
        service.publish.assert_not_called()
        assert (await repo.mix(mix, "owner"))["enabled"]
        async with service.changes:
            with pytest.raises(PlaylistError):
                await service.loosen("other", held["id"])
            await service.loosen("owner", held["id"])
            with pytest.raises(PlaylistError):
                await service.loosen("owner", held["id"])
        saved = Definition.model_validate_json((await repo.mix(mix, "owner"))["definition"])
        assert saved.max_per_artist == spec.max_per_artist + 1
        assert [r["state"] for r in await repo.runs(mix)] == ["queued", "discarded"]


async def test_prompt_uses_remaining_pool_only_after_bounded_retries(tmp_path: Path) -> None:
    async with service_at(tmp_path / "db") as service:
        proposal = {
            "tracks": [{"artist": "Meadow", "title": "Low Sun", "album": "", "version": ""}]
        }
        order = {
            "goal": "Daylight",
            "constraints_satisfied": True,
            "selections": [{"id": "candidate-0", "reason": "Fits the theme.", "fit": "meets"}],
        }
        service.curator.api = AsyncMock(side_effect=[proposal, proposal, proposal, order])
        service.resolver.resolve = AsyncMock(
            return_value=Track(id="one", artist="Meadow", title="Low Sun")
        )
        ident, _ = await service.requests.create(
            "owner",
            "new-prompt-0001",
            PlaylistRequest(
                name="A day outside",
                prompt="Warm songs",
                count=4,
            ),
        )
        (run,) = await service.repo.runs(ident)
        await service.process(run["id"])
        preview = await service.repo.run(run["id"])
        assert preview["state"] == "preview", preview
        assert preview["data"]["minimum"] == 4 and len(preview["data"]["selected"]) == 1
        assert service.curator.api.await_count == 4


async def test_described_selection_resumes_at_the_interrupted_lookup(tmp_path: Path) -> None:
    async with service_at(tmp_path / "db") as service:
        songs = [
            Track(id=str(i), artist="Meadow", title=title)
            for i, title in enumerate(("Sun", "Low Tide"))
        ]
        proposal = {
            "tracks": [dict(artist=s.artist, title=s.title, album="", version="") for s in songs]
        }
        order = {
            "goal": "Daylight",
            "constraints_satisfied": True,
            "selections": [
                dict(id=f"candidate-{s.id}", reason="Fits.", fit="meets") for s in songs
            ],
        }
        service.curator.api = AsyncMock(side_effect=[proposal, order])
        service.resolver.resolve = AsyncMock(
            side_effect=[
                songs[0],
                CatalogError("rate_limited", "wait", retry_after=90),
                songs[1],
            ]
        )
        ident, _ = await service.requests.create(
            "owner",
            "resuming-prompt",
            PlaylistRequest(name="Day", prompt="Warm songs", count=2, preview=True),
        )
        (run,) = await service.repo.runs(ident)
        await service.process(run["id"])
        held = await service.repo.run(run["id"])
        assert held["state"] == "queued" and held["data"]["progress"]
        await service.repo.update(held["id"], "queued", {**held["data"], "retry_at": 0})
        await service.tick()
        preview = await service.repo.run(run["id"])
        assert preview["state"] == "preview" and "progress" not in preview["data"]
        assert [s["title"] for s in preview["data"]["selected"]] == ["Sun", "Low Tide"]
        assert service.curator.api.await_count == 2
        assert service.resolver.resolve.await_count == 3

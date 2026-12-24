"""Review applies to the actual preview the agent read, even when a run ID is reused."""

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from shijhon.playlists import discovery
from shijhon.playlists.model import Definition
from shijhon.playlists.presets import PRESETS, preset_definition
from shijhon.playlists.service import without_refused
from tests.unit.test_agent_playlist_management import connect
from tests.unit.test_agents import app_at, call
from tests.unit.test_preview_edits import change, gap, preview, track


@pytest.mark.anyio
@pytest.mark.parametrize("preset", PRESETS)
async def test_an_agent_rename_keeps_the_mix_preset(tmp_path: Path, preset: str) -> None:
    async with app_at(tmp_path / "db") as (app, http):
        token = await connect(http, "create status history library")
        definition = preset_definition(preset)
        repo = app.service.repo
        ident = await repo.create("owner", definition)
        response = await call(
            http,
            token,
            "update_discovery_mix",
            {"request_id": ident, "mix": {"name": "New title"}},
        )
        assert response["request"]["rules"]["preset"] == preset
        saved = Definition.model_validate_json((await repo.mix(ident, "owner"))["definition"])
        assert saved == definition.model_copy(update={"name": "New title"})


@pytest.mark.anyio
async def test_agent_rule_edits_and_refreshes_cannot_replace_an_edited_preview(
    tmp_path: Path,
) -> None:
    async with app_at(tmp_path / "db") as (app, http):
        token = await connect(http, "create status history library")
        service = app.service
        initial = await preview(service, Definition(count=2), [track(0), track(1)])
        edited = await change(service, initial, "remove", position="0")
        request = {"request_id": initial["mix"]}
        for tool, change_args in (
            ("update_discovery_mix", {"mix": {"name": "New rules"}}),
            ("manage_playlist_refresh", {"action": "refresh"}),
            ("manage_playlist_refresh", {"action": "preview"}),
        ):
            refused = await call(http, token, tool, request | change_args)
            assert refused["error"]["code"] == "conflict", refused
            assert await service.repo.runs(initial["mix"]) == [edited]
        reviewed = await call(
            http,
            token,
            "review_playlist_preview",
            request
            | {
                "run_id": edited["id"],
                "action": "discard",
                "preview_revision": edited["data"]["preview_revision"],
            },
        )
        assert reviewed["ok"]
        allowed = await call(
            http, token, "update_discovery_mix", request | {"mix": {"name": "New rules"}}
        )
        assert allowed["ok"] and allowed["request"]["name"] == "New rules"


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["publish", "discard"])
async def test_mcp_review_rechecks_replaced_and_capped_previews(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    async with app_at(tmp_path / "db") as (app, http):
        service = app.service
        token = await connect(http, "create status history library")
        initial = await preview(service, Definition(count=2), [track(0), track(1)])
        request = {"request_id": initial["mix"]}
        original = (await call(http, token, "get_playlist_request", request))["request"]
        review = request | {"run_id": original["run"], "action": action, "enable_refreshes": False}
        assert "preview_revision" not in original

        monkeypatch.setattr(
            discovery, "history_inputs", AsyncMock(return_value=([], 0, set(), set()))
        )
        monkeypatch.setattr(discovery, "discover", AsyncMock(return_value=([track(2)], {})))
        shorter = await change(service, initial, "remove", position="0")
        edited = await change(service, shorter, "replace", token=gap(shorter))
        assert len(edited["data"]["selected"]) == len(original["selected"])
        assert edited["id"] == original["run"]
        stale = await call(http, token, "review_playlist_preview", review)
        assert stale["error"]["code"] == "conflict"
        assert await service.repo.run(initial["id"]) == edited

        current = (await call(http, token, "get_playlist_request", request))["request"]
        assert current["selected"][0]["title"] == track(2).title
        assert current["preview_revision"] == edited["data"]["preview_revision"]
        assert "preview_revision" in current["next"]
        # Preparation can return the same run to review again after hitting a cap.
        without_refused(edited["data"], [track(2), track(1)], {"s2": "daily_limit"})
        await service.repo.update(edited["id"], "preview", edited["data"])
        previous = review | {"preview_revision": current["preview_revision"]}
        stale = await call(http, token, "review_playlist_preview", previous)
        assert stale["error"]["code"] == "conflict"
        assert await service.repo.run(initial["id"]) == edited

        final = (await call(http, token, "get_playlist_request", request))["request"]
        assert final["preview_revision"] != current["preview_revision"]
        fresh = review | {"preview_revision": final["preview_revision"]}
        done = await call(http, token, "review_playlist_preview", fresh)
        assert done["ok"], done
        latest = await service.repo.run(initial["id"])
        assert latest["state"] == ("publishing" if action == "publish" else "discarded")

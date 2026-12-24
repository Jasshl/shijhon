"""Edits affect one review, never the mix rules, schedule or native playlist."""

from __future__ import annotations

import time
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from shijhon.catalog.base import CatalogError
from shijhon.catalog.model import CatalogRef, CatalogRelease, CatalogTrack, ReleaseKind
from shijhon.dashboard.playlists import Pages as MixPages
from shijhon.playlists import candidates, discovery, refresh
from shijhon.playlists.edits import remember, remembered
from shijhon.playlists.model import Definition, PlaylistError, Track
from shijhon.playlists.preview_edits import check_revision, controls, edit
from shijhon.playlists.requests import PlaylistRequest
from shijhon.playlists.service import Playlists, without_refused
from shijhon.taste.steering import Hidden, Settings
from tests.harness.dashboard import forms
from tests.unit.test_discovery_ranking import song
from tests.unit.test_playlist_request_pages import web
from tests.unit.test_playlist_requests import connected, service_at

pytestmark = pytest.mark.anyio


def track(i: int) -> Track:
    return Track(id=f"s{i}", artist=f"Glass Meadow {i}", title=f"Embers {i}")


async def preview(
    service: Playlists, spec: Definition, tracks: list[Track], *, mix: str = ""
) -> dict[str, Any]:
    repo = service.repo
    ident = mix or await repo.create("owner", spec)
    run = await repo.enqueue(ident, review=True, enable_after=True)
    data = await service.freeze(
        spec, tracks, "baseline", spec.name, history_from=77, history_count=91, skipped=2
    )
    data.update(
        enable_after=True,
        publish_after_generation=False,
        history_source="shijhon",
        history_complete=True,
    )
    refresh.completion(data, spec, Settings())
    await repo.update(run, "preview", data)
    return await repo.run(run)


def form(run: dict[str, Any], action: str, **fields: str) -> dict[str, str]:
    return {
        "run": run["id"],
        "revision": run["data"].get("preview_revision", ""),
        "action": action,
        "csrf": "csrf",
        **fields,
    }


async def change(
    service: Playlists, run: dict[str, Any], action: str, **fields: str
) -> dict[str, Any]:
    connection = await service.connection("owner")
    await edit(service, connection, run["mix"], form(run, action, **fields))
    return await service.repo.run(run["id"])


def ids(run: dict[str, Any]) -> list[str]:
    return [t["id"] for t in run["data"]["selected"]]


def gap(run: dict[str, Any], index: int = 0) -> str:
    view = controls(run)
    assert view
    return view["removed"][index]["token"]


def swap_token(run: dict[str, Any]) -> str:
    view = controls(run)
    assert view
    return view["replacement"]["token"]


async def test_removing_several_songs_and_undo_after_reopen(tmp_path: Path) -> None:
    path = tmp_path / "db"
    async with service_at(path) as service:
        initial = await preview(service, Definition(count=4), [track(i) for i in range(4)])
        mix = await service.repo.mix(initial["mix"], "owner")
        first = await change(service, initial, "remove", position="1")
        assert ids(first) == ["s0", "s2", "s3"]
        assert first["data"]["short"] and first["data"]["minimum"] == 4
        second = await change(service, first, "remove", position="1")
        third = await change(service, second, "remove", position="0")
        assert ids(third) == ["s3"]
        assert not (await remembered(service.repo.store, initial["mix"])).removed
    async with service_at(path) as service:
        middle = await change(service, third, "undo_remove", token=gap(first))
        assert ids(middle) == ["s1", "s3"]
        later = await change(service, middle, "undo_remove", token=gap(second))
        restored = await change(service, later, "undo_remove", token=gap(third))
        assert restored["state"] == "preview"
        assert restored["data"]["selected"] == initial["data"]["selected"]
        assert not restored["data"]["short"]
        assert restored["data"]["enable_after"]
        assert await service.repo.mix(initial["mix"], "owner") == mix
        with pytest.raises(PlaylistError, match="preview changed"):
            check_revision(restored, form(initial, "publish"))


async def test_only_the_latest_owned_generated_preview_can_change(tmp_path: Path) -> None:
    async with service_at(tmp_path / "db") as service:
        first = await preview(service, Definition(count=1), [track(0)])
        other = await preview(service, Definition(count=1), [track(1)])
        owner = await service.connection("owner")
        for connection, ident in ((connected("neighbor"), first["mix"]), (owner, other["mix"])):
            with pytest.raises(PlaylistError):
                await edit(service, connection, ident, form(first, "remove", position="0"))
        for position in ("-1", "1", "01", "999999999", "", "1.0"):
            with pytest.raises(PlaylistError):
                await change(service, first, "remove", position=position)
        assert first == await service.repo.run(first["id"])
        empty = await change(service, first, "remove", position="0")
        assert not ids(empty) and not empty["data"].get("clear_inbox")
        with pytest.raises(PlaylistError, match="at least one"):
            check_revision(empty, form(empty, "publish"))
        with pytest.raises(PlaylistError):
            await change(service, first, "remove", position="0")
        with pytest.raises(PlaylistError):
            await change(service, empty, "undo_remove", token="invented")
        for unsafe in (
            {"intent": "create"},
            {"restored_from": "earlier"},
            {"clear_inbox": True},
            {"agent": {"kind": "edit"}},
            {"definition": {"mode": "tracks"}},
            {"definition": {"mode": "import"}},
        ):
            assert controls({**first, "data": first["data"] | unsafe}) is None
        await service.repo.update(first["id"], "publishing", empty["data"])
        with pytest.raises(PlaylistError):
            await change(service, empty, "undo_remove", token=gap(empty))


async def test_daily_cap_keeps_undo_in_order_and_prepared_ids_aligned(tmp_path: Path) -> None:
    async with service_at(tmp_path / "db") as service:
        initial = await preview(service, Definition(count=4), [track(i) for i in range(4)])
        held = await change(service, initial, "remove", position="2")
        data = held["data"]
        tracks = [Track.model_validate(t) for t in data["selected"]]
        without_refused(data, tracks, {"s0": "daily_limit"})
        data["native_ids"] = ["n1", "n3"]
        await service.repo.update(held["id"], "preview", data)
        capped = await service.repo.run(held["id"])
        shorter = await change(service, capped, "remove", position="1")
        assert ids(shorter) == ["s1"] and shorter["data"]["native_ids"] == ["n1"]
        undo = await change(service, shorter, "undo_remove", token=gap(shorter))
        assert ids(undo) == ["s1", "s3"] and undo["data"]["native_ids"] == ["n1", "n3"]
        again = await change(service, undo, "undo_remove", token=gap(capped))
        assert ids(again) == ["s1", "s2", "s3"] and again["data"]["daily_limit"] == 1
        assert not again["data"]["native_ids"]  # s2 still needs preparation and cap checks
        assert again["data"]["short"]


async def test_undo_replacement_restores_prepared_tracks_and_expires_on_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with service_at(tmp_path / "db") as service:
        initial = await preview(service, Definition(count=4), [track(i) for i in range(4)])
        initial["data"]["native_ids"] = ["n0", "n1", "n2", "n3"]
        await service.repo.update(initial["id"], "preview", initial["data"])
        first = await change(service, initial, "remove", position="0")
        second = await change(service, first, "remove", position="1")
        service.history.sync = AsyncMock(return_value=([], 0))
        monkeypatch.setattr(discovery, "discover", AsyncMock(return_value=([track(4)], 0)))
        swapped = await change(service, second, "replace", token=gap(second))
        assert ids(swapped) == ["s1", "s4", "s3"] and not swapped["data"]["native_ids"]
        restored = await change(service, swapped, "undo_remove", token=swap_token(swapped))
        assert ids(restored) == ["s1", "s2", "s3"]
        assert restored["data"]["native_ids"] == ["n1", "n2", "n3"]
        assert gap(restored) == gap(first)
        assert not restored["data"]["preview_excluded"]
        assert service.history.sync.await_count == 1
        swapped = await change(service, restored, "replace", token=gap(first))
        token = swap_token(swapped)
        edited = await change(service, swapped, "remove", position="2")
        with pytest.raises(PlaylistError, match="preview changed"):
            await change(service, edited, "undo_remove", token=token)
        selected = [Track.model_validate(t) for t in swapped["data"]["selected"]]
        without_refused(swapped["data"], selected, {"s4": "daily_limit"})
        assert "preview_replacement" not in swapped["data"]


@pytest.mark.parametrize("action", ["untouched", "cap", "remove", "undo_remove", "replace"])
async def test_next_due_refresh_replaces_only_untouched_shortfalls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    async with service_at(tmp_path / "db") as service:
        repo = service.repo
        spec = Definition(count=5, cadence="daily")
        mix = await repo.create("owner", spec)
        await repo.store.execute("UPDATE playlist_mixes SET due=0,enabled=1 WHERE id=?", [mix])

        async def generate(*args: Any) -> dict[str, Any]:
            return await service.freeze(
                spec, [track(0), track(1)], "", "", history_from=0, history_count=0, skipped=0
            )

        service.generate = AsyncMock(side_effect=generate)
        await service.tick()
        (held,) = await repo.runs(mix)
        assert held["automatic"] and held["state"] == "preview"
        assert held["data"]["short"] and held["data"]["publish_after_generation"]
        if action == "cap":
            without_refused(held["data"], [track(0), track(1)], {"s0": "daily_limit"})
            assert held["data"]["preview_revision"]
            await repo.update(held["id"], "preview", held["data"])
        elif action != "untouched":
            held = await change(service, held, "remove", position="0")
            if action != "remove":
                service.history.sync = AsyncMock(return_value=([], 0))
                monkeypatch.setattr(discovery, "discover", AsyncMock(return_value=([track(2)], 0)))
                held = await change(service, held, action, token=gap(held))
            assert held["data"]["short"]
        await repo.store.execute("UPDATE playlist_mixes SET due=0 WHERE id=?", [mix])
        await service.tick()
        if action in ("untouched", "cap"):
            assert [r["state"] for r in await repo.runs(mix)] == ["preview", "discarded"]
            assert service.generate.await_count == 2
        else:
            assert await repo.runs(mix) == [held]
            assert service.generate.await_count == 1
        assert (await repo.mix(mix, "owner"))["enabled"]


async def test_stale_mix_forms_cannot_overwrite_an_edited_preview(tmp_path: Path) -> None:
    async with service_at(tmp_path / "db") as service:
        initial = await preview(service, Definition(count=2), [track(0), track(1)])
        url = f"/shijhon/playlists/{initial['mix']}"
        action = f"{url}/action"
        async with web(service, MixPages) as client:
            old = forms((await client.get(url)).text)
            held = await change(service, initial, "remove", position="0")
            restored = await change(service, held, "undo_remove", token=gap(held))
            for path, data, message in (
                (action, {**old[action], "action": "generate"}, "Finish or discard"),
                (action, {**old[action], "action": "discard"}, "preview changed"),
                (action, {**old[action], "action": "delete"}, "discard the edited preview"),
                (url, {**old[url], "name": "New rules"}, "discard the edited preview"),
            ):
                refused = await client.post(path, data=data)
                assert refused.status_code == 200 and message in refused.text, data
                assert await service.repo.runs(initial["mix"]) == [restored]
            accepted = await client.post(action, data=form(restored, "discard"))
            assert accepted.status_code == 303
            assert (await service.repo.run(initial["id"]))["state"] == "discarded"


async def test_discovery_page_publishes_only_the_visible_preview(tmp_path: Path) -> None:
    async with service_at(tmp_path / "db") as service:
        initial = await preview(service, Definition(count=2), [track(0), track(1)])
        url = f"/shijhon/playlists/{initial['mix']}"
        action = f"{url}/action"
        async with web(service, MixPages) as client:
            page = (await client.get(url)).text
            assert page.count("Remove from this preview") == 2
            assert (
                await client.post(action, data=form(initial, "remove", position="0"))
            ).status_code == 303
            shown = (await client.get(url)).text
            assert "Find a replacement" in shown and "Publish 1 song" in shown
            assert shown.count("Remove from this preview") == 1
            fields = forms(shown)[action]
            assert fields["revision"] and fields["confirm_count"] == "1"
            refused = await client.post(action, data=form(initial, "publish", confirm_count="1"))
            assert "preview changed" in refused.text
            accepted = await client.post(
                action, data={**fields, "action": "publish", "refresh": "weekly"}
            )
            assert accepted.status_code == 303, accepted.text
        saved = await service.repo.run(initial["id"])
        assert saved["state"] == "publishing" and ids(saved) == ["s1"]
        assert saved["data"]["confirm_short"] and saved["data"]["enable_after"]


async def test_replacement_uses_mix_filters_and_keeps_other_tracks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with service_at(tmp_path / "db") as service:
        spec = Definition(
            count=3,
            preset="discover_weekly",
            exclude_genres=["Haze"],
            max_per_artist=1,
            ai=True,
            brief="Winter light",
        )
        repo = service.repo
        mix = await repo.create("owner", spec)
        previous = await repo.enqueue(mix)
        await repo.update(previous, "published", {"selected": [track(5).model_dump()]})
        await repo.store.execute(
            "UPDATE playlist_mixes SET playlist_id='native',published='prior',enabled=1,due=81"
            " WHERE id=?",
            [mix],
        )
        await remember(repo.store, mix, previous, [track(6)], [])
        before = await repo.mix(mix, "owner")
        initial = await preview(service, spec, [track(i) for i in range(3)], mix=mix)
        pool = [
            *(song(i, native=True) for i in range(3)),
            song(3, native=True, artist=track(0).artist),
            *(song(i, native=True) for i in range(4, 7)),
            song(7, native=True, tag="Haze"),
            song(8, "library", native=True),
            song(9, native=True),
        ]
        monkeypatch.setattr(candidates, "candidates", AsyncMock(return_value=pool))
        service.history.sync = AsyncMock(
            return_value=([{**track(4).model_dump(), "at": time.time()}], 1)
        )
        service.curator.select = AsyncMock(side_effect=AssertionError("unexpected AI call"))
        service.publish = AsyncMock()
        held = await change(service, initial, "remove", position="1")
        replaced = await change(service, held, "replace", token=gap(held))
        assert ids(replaced) == ["s0", "s9", "s2"]
        assert replaced["state"] == "preview" and not replaced["data"]["short"]
        for key in ("definition", "baseline", "original_name", "history_count", "enable_after"):
            assert replaced["data"][key] == initial["data"][key]
        assert await repo.mix(mix, "owner") == before
        assert ids(await repo.run(previous)) == ["s5"]
        held = await change(service, replaced, "remove", position="1")
        with pytest.raises(PlaylistError, match="No other song"):
            await change(service, held, "replace", token=gap(held))
        assert await repo.run(held["id"]) == held
        service.publish.assert_not_called()


async def test_late_catalog_answer_never_overwrites_undo_or_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with service_at(tmp_path / "db") as service:
        initial = await preview(service, Definition(count=1), [track(0)])
        held = await change(service, initial, "remove", position="0")
        service.history.sync = AsyncMock(return_value=([], 0))

        async def late(*args: Any, **kwargs: Any) -> tuple[list[Track], int]:
            assert not service.changes.locked()
            await change(service, held, "undo_remove", token=gap(held))
            return [track(1)], 0

        monkeypatch.setattr(discovery, "discover", late)
        with pytest.raises(PlaylistError, match="preview changed"):
            await change(service, held, "replace", token=gap(held))
        restored = await service.repo.run(initial["id"])
        assert ids(restored) == ["s0"]
        held = await change(service, restored, "remove", position="0")

        async def pause(*args: Any, **kwargs: Any) -> tuple[list[Track], int]:
            await service.repo.pause(held["mix"])
            return [track(1)], 0

        monkeypatch.setattr(discovery, "discover", pause)
        saved = await change(service, held, "replace", token=gap(held))
        assert ids(saved) == ["s1"] and not saved["data"]["enable_after"]


def album(i: int, artist: str) -> CatalogRelease:
    ref = CatalogRef("demo", str(i))
    song = CatalogTrack(CatalogRef("demo", f"s{i}"), f"Light {i}", artist, 150000, album=ref)
    return CatalogRelease(ref, f"Lights {i}", artist, ReleaseKind.ALBUM, "2031-02-01", (song,))


async def test_new_releases_replace_one_album_and_keep_approved_effects(tmp_path: Path) -> None:
    async with service_at(tmp_path / "db") as service:
        albums = [album(i, artist) for i, artist in enumerate(("Sea", "Day", "Sea", "Snow"))]
        catalog = SimpleNamespace(
            key="demo", album=AsyncMock(side_effect=lambda ident: albums[int(ident)])
        )
        service.catalog = catalog
        service.new_releases = SimpleNamespace(
            available=True,
            status=AsyncMock(
                return_value=SimpleNamespace(enabled=True, state="", checked_at=1, checking=False)
            ),
            today=lambda: date(2031, 2, 1),
            releases=AsyncMock(return_value=albums),
            ranking=AsyncMock(
                return_value={
                    str(a.ref): SimpleNamespace(artist_id=a.artist, score=1, reason="Favorite")
                    for a in albums
                }
            ),
        )
        service.taste = SimpleNamespace(
            steering=SimpleNamespace(
                settings=AsyncMock(return_value=Settings()),
                hidden=AsyncMock(return_value=Hidden()),
                hidden_tracks=AsyncMock(return_value=set()),
            )
        )
        spec = Definition(count=2, new_from_artists=True, max_per_artist=1)
        selected, _ = await refresh.from_artists(
            service, await service.connection("owner"), spec, None
        )
        assert [s.title for s in selected] == ["Light 0", "Light 1"]
        first = await preview(service, spec, selected)
        held = await change(service, first, "remove", position="1")
        assert [r["ref"] for r in held["data"]["releases"]] == ["demo:0"]
        lookup = catalog.album.side_effect
        catalog.album.side_effect = CatalogError("rate_limited", "busy")
        with pytest.raises(PlaylistError, match="catalog is unavailable"):
            await change(service, held, "replace", token=gap(held))
        restored = await change(service, held, "undo_remove", token=gap(held))
        assert restored["data"]["releases"] == first["data"]["releases"]
        catalog.album.side_effect = lookup
        again = await change(service, restored, "remove", position="1")
        result = await change(service, again, "replace", token=gap(again))
        assert [r["ref"] for r in result["data"]["releases"]] == ["demo:0", "demo:3"]
        assert result["data"]["releases"][0] == first["data"]["releases"][0]
        assert [s["title"] for s in result["data"]["selected"]] == ["Light 0", "Light 3"]
        assert not result["data"].get("short")
        catalog.album.side_effect = AssertionError("Undo must use the approved release snapshot")
        original = await change(service, result, "undo_remove", token=swap_token(result))
        assert original["data"]["selected"] == first["data"]["selected"]
        assert original["data"]["releases"] == first["data"]["releases"]


async def test_described_page_uses_only_unused_resolved_candidates(tmp_path: Path) -> None:
    async with service_at(tmp_path / "db") as service:
        choices = [track(i) for i in range(3)]
        proposal = {
            "tracks": [dict(artist=s.artist, title=s.title, album="", version="") for s in choices]
        }
        order = {
            "goal": "Daylight",
            "constraints_satisfied": True,
            "selections": [
                {"id": f"candidate-{i}", "reason": "Fits.", "fit": "meets"} for i in range(2)
            ],
        }
        service.curator.api = AsyncMock(side_effect=[proposal, order])
        service.resolver.resolve = AsyncMock(side_effect=choices)
        ident, _ = await service.requests.create(
            "owner", "review-prompt", PlaylistRequest(prompt="Winter light", count=2, preview=True)
        )
        (run,) = await service.repo.runs(ident)
        await service.process(run["id"])
        initial = await service.repo.run(run["id"])
        assert initial["state"] == "preview", initial
        url = f"/shijhon/playlists/describe/{ident}"
        async with web(service) as client:
            page = (await client.get(url)).text
            assert "Remove from this preview" in page and "Embers 2" not in page
            remove = form(initial, "remove", position="0")
            assert (await client.post(url, data=remove)).status_code == 303
            held = await service.repo.run(run["id"])
            assert ids(held) == ["s1"] and held["data"]["short"]
            notice = (await client.get(url)).text
            assert "Undo" in notice and "Find a replacement" in notice
            fields = forms(notice)[url]
            assert fields["token"] == gap(held)
            assert (await client.post(url, data={**fields, "action": "replace"})).status_code == 303
            restored = await service.repo.run(run["id"])
            assert ids(restored) == ["s2", "s1"] and not restored["data"]["short"]
            for action in ("publish", "discard"):
                stale = await client.post(url, data=form(initial, action))
                assert "preview changed" in stale.text
                assert await service.repo.run(run["id"]) == restored
            status = await service.requests.status("owner", ident)
            assert status["coverage"]["songs"] == 2
            assert [s["fit"] for s in status["selected"]] == ["", "meets"]
            assert "alternatives" not in status and "Embers 0" not in str(status)
            page = (await client.get(url)).text
            assert "Undo replacement" in page
            undo = {**forms(page)[url], "action": "undo_remove"}
            assert (await client.post(url, data=undo)).status_code == 303
            original = await service.repo.run(run["id"])
            assert original["data"]["selected"] == initial["data"]["selected"]
            assert original["data"]["curation"] == initial["data"]["curation"]
            assert (await client.post(url, data=form(original, "publish"))).status_code == 303
        assert (await service.repo.run(run["id"]))["state"] == "publishing"
        assert service.curator.api.await_count == 2
        assert service.resolver.resolve.await_count == 3

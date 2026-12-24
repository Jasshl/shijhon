"""Taste tools, renewed consent and publication credit over the MCP endpoint."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from shijhon.playlists import discovery
from shijhon.playlists.model import Definition
from shijhon.playlists.requests import PlaylistRequest, digest
from tests.unit.test_agent_playlist_management import connect, latest, tracks
from tests.unit.test_agents import ISSUER, RESOURCE, app_at, begin, call, finish
from tests.unit.test_playlist_explicit_tracks import SONGS, install
from tests.unit.test_taste import World

pytestmark = pytest.mark.anyio


async def test_old_status_and_history_tokens_need_new_consent_even_after_rotation(
    tmp_path: Path,
) -> None:
    async with app_at(tmp_path / "db") as (app, http):
        app.service.taste = World(app.service.repo.store).taste
        scopes = "create history status"
        native = install(app.service)
        previous = await finish(http, await begin(http, scopes), scopes)
        await app.oauth.store.execute("UPDATE agent_oauth_tokens SET discovery_consent=0")
        # A previously issued refresh token must never pick up the newer consent by itself.
        refresh = {
            "grant_type": "refresh_token",
            "client_id": previous["client_id"],
            "refresh_token": previous["refresh_token"],
            "resource": RESOURCE,
        }
        token = previous["access_token"]
        create = {
            "request": {"name": "Night", "tracks": tracks("Night Bloom")},
            "idempotency_key": "existing-connection",
        }
        made = await call(http, token, "create_playlist", create)
        ident = made["request"]["id"]
        await latest(app.service, ident)
        assert [s["id"] for s in native["entry"]] == ["n1"]
        for _ in range(2):
            current = await call(http, token, "get_playlist_request", {"request_id": ident})
            assert current["request"]["state"] == "published"
            caps = await call(http, token, "get_capabilities")
            assert caps["features"]["request_status"]["ready"]
            assert caps["features"]["playlist_feedback"]["reconnect"]
            assert not caps["features"]["taste"]["ready"]
            for name, args in (
                ("get_playlist_feedback", {"request_id": "mine"}),
                ("get_taste", {}),
                ("get_suggestions", {}),
            ):
                answer = await call(http, token, name, args)
                assert answer["error"]["code"] == "permission_required", answer
            fresh = await http.post(ISSUER + "/token", data=refresh)
            assert fresh.status_code == 200
            token = fresh.json()["access_token"]
            refresh["refresh_token"] = fresh.json()["refresh_token"]
        renewed = await finish(http, await begin(http, scopes, previous["client_id"]), scopes)
        assert (await call(http, renewed["access_token"], "get_taste"))["ok"]
        # The renewed grant does not confer new powers on an old token family either.
        rotated = (await http.post(ISSUER + "/token", data=refresh)).json()["access_token"]
        assert not (await call(http, rotated, "get_taste"))["ok"]


async def test_hidden_does_not_identify_one_star_ratings(tmp_path: Path) -> None:
    async with app_at(tmp_path / "db") as (app, http):
        store = app.service.repo.store
        world = World(store)
        app.service.taste = world.taste
        await store.execute(
            "INSERT INTO taste_ratings (owner_id,kind,item_id,rating,first_seen)"
            " VALUES ('owner','song','s1',1,5)"
        )
        await world.steering.steer("owner", "hide", "song", "s2", source="dashboard")
        await world.steering.steer("owner", "not_for_me", "song", "s3", source="dashboard")
        token = await connect(http, "history steer")
        taste = await call(http, token, "get_taste")
        assert taste["steering"] == []
        assert taste["hidden"] == [
            {"kind": "song", "item_id": ident} for ident in ("s1", "s2", "s3")
        ]
        changes = [dict(action="unhide", **item) for item in taste["hidden"]]
        preview = await call(http, token, "steer", {"changes": changes, "dry_run": True})
        assert [item["result"] for item in preview["changes"]] == ["valid"] * 3
        ratings = await connect(http, "history ratings")
        full = await call(http, ratings, "get_taste")
        assert {item["item_id"] for item in full["steering"]} == {"s2", "s3"}


async def test_a_steering_retry_needs_no_new_name_lookup(tmp_path: Path) -> None:
    async with app_at(tmp_path / "db") as (app, http):
        store = app.service.repo.store
        app.service.taste = World(store).taste
        await store.execute(
            "INSERT INTO new_release_follows (owner_id,artist_id,name,mode,source,set_at)"
            " VALUES ('owner','a1','Mira Quill','always','dashboard',0)"
        )
        token = await connect(http, "steer")
        payload = {
            "changes": [{"kind": "artist", "action": "automatic", "name": "Mira Quill"}],
            "idempotency_key": "reset-my-artist",
        }
        first = await call(http, token, "steer", payload)
        assert first["changes"][0]["item_id"] == "a1"
        assert not await store.fetchall("SELECT * FROM new_release_follows")
        assert await call(http, token, "steer", payload) == first
        conflict = await call(http, token, "steer", payload | {"rating_steering": False})
        assert conflict["error"]["code"] == "conflict"


async def test_steering_and_raw_ratings_are_distinct_permissions(tmp_path: Path) -> None:
    async with app_at(tmp_path / "db") as (app, http):
        store = app.service.repo.store
        world = World(store)
        app.service.taste = world.taste
        await world.song("s1", "album", [("a1", "Mira Quill")])
        await store.execute(
            "INSERT INTO taste_artists (owner_id,artist_id,name,affinity,play_count,reason)"
            " VALUES ('owner','a1','Mira Quill',3,5,'5 plays; rated highly')"
        )
        await store.execute(
            "INSERT INTO taste_ratings (owner_id,kind,item_id,rating,first_seen)"
            " VALUES ('owner','song','s1',4,0),('another','album','theirs',5,0)"
        )
        read = await connect(http, "history")
        result = await call(http, read, "get_taste")
        assert result["basis"]["plays"] == 5 and "ratings" not in result["basis"]
        assert result["artists"][0]["reason"] == "5 plays"
        assert result["settings"]["rating_steering"]
        args = {
            "changes": [
                {"action": "less", "kind": "artist", "name": "Mira Quill"},
                {"action": "boost", "kind": "genre", "name": "Dream Pop"},
                {"action": "always_follow", "kind": "artist", "item_id": "a1"},
            ],
            "rating_steering": False,
            "idempotency_key": "prefer-quieter",
        }
        assert (await call(http, read, "steer", args))["error"]["missing_permissions"] == ["steer"]
        section = {"sections": ["ratings"]}
        denied = await call(http, read, "get_taste", section)
        assert denied["error"]["missing_permissions"] == ["ratings"]
        writer = await connect(http, "steer")
        preview = await call(http, writer, "steer", {**args, "dry_run": True})
        assert all(c["result"] == "would_change" for c in preview["changes"])
        assert (await world.steering.settings("owner")).rating_steering
        changed = await call(http, writer, "steer", args)
        assert changed["remaining"] == 196
        assert changed["rating_undo_id"] and all(c["undo_id"] for c in changed["changes"])
        assert await call(http, writer, "steer", args) == changed
        assert not (await world.steering.settings("owner")).rating_steering
        after = await call(http, read, "get_taste")
        assert after["artists"][0]["steering"] == "less"
        assert after["follows"] == [{"artist_id": "a1", "name": "Mira Quill", "mode": "always"}]
        ratings = await connect(http, "history ratings")
        rated = await call(http, ratings, "get_taste", section)
        assert rated["ratings"] == [{"kind": "song", "item_id": "s1", "rating": 4}]
        assert (await call(http, ratings, "steer", args))["error"]["missing_permissions"] == [
            "steer"
        ]


async def test_suggested_picks_use_the_grant_and_credit_only_what_published(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with app_at(tmp_path / "db") as (app, http):
        service = app.service
        store = service.repo.store
        world = World(store)
        service.taste = world.taste
        service.exposures = world.logs
        native = install(service)
        del service.preferences  # Exercise the default share that counts as done.
        track = SONGS["Night Bloom"].model_copy(
            update={"source": "library", "numbers": {"new_song": 1.0, "pop": 3.0}, "score": 2.5}
        )
        monkeypatch.setattr(discovery, "suggestions", AsyncMock(return_value=[track]))
        token = await connect(http, "create status history")
        other = await connect(http, "create status history")
        suggestions = await call(http, token, "get_suggestions", {"count": 5})
        pick = suggestions["songs"][0]
        assert "song_id" not in pick and pick["new_song"]
        assert not await store.fetchall("SELECT * FROM taste_exposures")
        # A missing track before the pick cannot shift its source to the next song.
        request = {
            "name": "Evening",
            "tracks": [*tracks("Unheard Song"), {"ref": pick["ref"]}, *tracks("Lantern Hall")],
        }
        payload = {"idempotency_key": "chosen-order", "request": request}
        assert not (await call(http, other, "create_playlist", payload))["ok"]
        forged = {**request, "tracks": [{"ref": pick["ref"], "title": "Grey Tide"}]}
        assert not (await call(http, token, "create_playlist", {**payload, "request": forged}))[
            "ok"
        ]
        await world.steering.steer("owner", "hide", "song", "n1", source="dashboard")
        created = await call(http, token, "create_playlist", payload)
        assert created["created"] and created["done_percent"] == 90 and created["minimum"] == 3
        request_id = created["request"]["id"]
        await latest(service, request_id)
        preview = (await call(http, token, "get_playlist_request", {"request_id": request_id}))[
            "request"
        ]
        assert preview["state"] == "preview" and preview["short"], preview
        assert preview["selected"][0]["hidden"] and "hidden" not in preview["selected"][1]
        assert not native and not await store.fetchall("SELECT * FROM taste_exposures")
        publish = {"request_id": request_id, "run_id": preview["run"], "action": "publish"}
        assert (await call(http, token, "review_playlist_preview", publish))["ok"]
        await latest(service, request_id)
        assert [s["id"] for s in native["entry"]] == ["n1", "n2"]
        rows = await store.fetchall("SELECT numbers FROM taste_exposures ORDER BY position")
        assert json.loads(rows[0][0])["source"] == "library"
        assert "source" not in json.loads(rows[1][0])
        service.requests._picks.clear()
        replay = await call(http, token, "create_playlist", payload)
        assert replay["ok"] and not replay["created"] and replay["request"]["id"] == request_id
        assert not replay["counts_as_done"]
        expired = await call(
            http, token, "create_playlist", {**payload, "idempotency_key": "new-list-2"}
        )
        assert not expired["ok"] and "expired" in expired["error"]["message"]
        added = await call(
            http,
            token,
            "add_playlist_tracks",
            {
                "request_id": request_id,
                "idempotency_key": "new-spot-1",
                "tracks": [tracks("Grey Tide")[0] | {"replaces": 1}],
            },
        )
        assert added["ok"], added
        await latest(service, request_id)
        rows = await store.fetchall(
            "SELECT numbers FROM taste_exposures WHERE run=? ORDER BY position",
            [added["request"]["run"]],
        )
        assert [json.loads(row[0]).get("source") for row in rows] == [None, "library", None]


async def test_old_explicit_requests_replay_but_a_new_goal_cannot_change(tmp_path: Path) -> None:
    async with app_at(tmp_path / "db") as (app, http):
        install(app.service)
        del app.service.preferences
        token = await connect(http)
        spec = {"name": "Evening", "tracks": tracks("Night Bloom", "Grey Tide")}
        args = {"request": spec, "idempotency_key": "explicit-count"}
        created = await call(http, token, "create_playlist", args)
        ident = created["request"]["id"]
        changed = args | {"request": spec | {"count": 10}}
        rejected = await call(http, token, "create_playlist", changed)
        assert rejected["error"]["code"] == "conflict"
        legacy = PlaylistRequest.model_validate(spec).canonical()
        await app.service.repo.store.execute(
            "UPDATE playlist_requests SET input_hash=? WHERE id=?", [digest(legacy), ident]
        )
        recovered = await call(http, token, "create_playlist", changed)
        assert not recovered["created"] and recovered["request"]["id"] == ident
        fresh = await call(
            http, token, "create_playlist", changed | {"idempotency_key": "new-goal"}
        )
        assert fresh["minimum"] == 9
        await latest(app.service, fresh["request"]["id"])
        held = await call(
            http, token, "get_playlist_request", {"request_id": fresh["request"]["id"]}
        )
        assert held["request"]["state"] == "preview"
        assert held["request"]["target_count"] == 10 and held["request"]["minimum"] == 9


async def test_changing_a_seeded_mix_or_release_mix_preserves_its_rules(tmp_path: Path) -> None:
    from tests.unit.test_playlist_requests import connected

    async with app_at(tmp_path / "db") as (app, http):
        service = app.service
        service.taste = World(service.repo.store).taste
        token = await connect(http, "create history library status")
        rules = {
            "seed_artists": ["Mira Quill"],
            "seed_songs": tracks("Night Bloom"),
            "exclude_genres": ["Folk"],
            "cadence": "daily",
            "name": "Lanterns",
        }
        ident = await service.repo.create("owner", Definition.model_validate(rules))
        result = await call(
            http, token, "update_discovery_mix", {"request_id": ident, "mix": {"count": 12}}
        )
        assert result["ok"], result
        saved = Definition.model_validate_json(
            (await service.repo.mix(ident, "owner"))["definition"]
        )
        assert saved == Definition.model_validate(rules | {"count": 12})
        assert result["request"]["rules"]["seed_artists"] == ["Mira Quill"]
        await service.repo.connect(connected(listens_source="listenbrainz"))
        release = {"new_from_artists": True, "enable_refreshes": True}
        payload = {"mix": release, "idempotency_key": "new-releases"}
        off = await call(http, token, "create_discovery_mix", payload)
        assert off["error"]["missing_configuration"] == ["new_releases"]
        service.new_releases = SimpleNamespace(
            status=AsyncMock(return_value=SimpleNamespace(enabled=True))
        )
        made = await call(http, token, "create_discovery_mix", payload)
        assert made["request"]["cadence"] == "daily"
        ident = made["request"]["id"]
        for incompatible in (
            {"new_from_artists": False},
            {"seed_artists": ["Mira Quill"]},
            {"count": 31},
            {"cadence": "weekly"},
        ):
            result = await call(
                http, token, "update_discovery_mix", {"request_id": ident, "mix": incompatible}
            )
            assert not result["ok"], result
        result = await call(
            http, token, "update_discovery_mix", {"request_id": ident, "mix": {"count": 19}}
        )
        assert result["request"]["rules"]["new_from_artists"]
        assert result["request"]["cadence"] == "daily"
        run = (await service.repo.runs(ident))[0]
        data = run["data"] | {"selected": [], "clear_inbox": True, "intent": "replace"}
        await service.repo.update(run["id"], "uncertain", data)
        await service.requests.rerun("owner", ident, actor="")
        assert (await service.repo.run(run["id"]))["state"] == "publishing"

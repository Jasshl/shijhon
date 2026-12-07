"""OAuth boundaries and partial configuration, with synthetic accounts and music."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urljoin, urlsplit

import anyio
import httpx
import pytest
from jinja2 import Environment, PackageLoader
from pydantic import SecretStr
from starlette.applications import Starlette

from shijhon.agents.app import Agents
from shijhon.agents.oauth import SCOPES, OAuth
from shijhon.config import AgentSettings
from shijhon.playlists import edits as owner_edits
from shijhon.playlists.api import API
from shijhon.playlists.model import Definition, Track
from shijhon.playlists.requests import RequestError
from shijhon.proxy.forwarding import Forwarding
from tests.harness.agents import callback_target
from tests.unit.test_playlist_requests import connected, service_at

BASE = "https://test.invalid"
ISSUER = BASE + "/shijhon/agents"
RESOURCE = BASE + "/shijhon/mcp"


@asynccontextmanager
async def app_at(path: Path, base: str = BASE):
    async with service_at(path, ai=False) as service:
        service.client.login = AsyncMock(
            return_value={
                "id": "owner",
                "username": "owner",
                "subsonicToken": "native-secret",
                "subsonicSalt": "salt",
            }
        )
        host = SimpleNamespace(
            forwarding=Forwarding(),
            dashboard=SimpleNamespace(
                env=Environment(
                    loader=PackageLoader("shijhon.dashboard", "templates"), autoescape=True
                )
            ),
        )
        app = Agents(host, service, base)
        async with anyio.create_task_group() as group:
            group.start_soon(app.run)
            await app.ready.wait()
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=base) as http:
                yield app, http
            group.cancel_scope.cancel()


async def begin(
    http: httpx.AsyncClient,
    scopes: str = "create status library",
    client_id: str = "",
    base: str = BASE,
) -> dict[str, Any]:
    if not client_id:
        reply = await http.post(
            base + "/shijhon/agents/register",
            json={
                "redirect_uris": ["http://127.0.0.1/callback"],
                "token_endpoint_auth_method": "none",
                "client_name": "Synthetic client",
                "scope": scopes,
            },
        )
        assert reply.status_code == 201, reply.text
        client_id = reply.json()["client_id"]
    client = client_id
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    )
    params = {
        "client_id": client,
        "response_type": "code",
        "redirect_uri": "http://127.0.0.1/callback",
        "resource": base + "/shijhon/mcp",
        "state": "state-123",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "scope": scopes,
    }
    authorized = await http.get(base + "/shijhon/agents/authorize", params=params)
    assert authorized.status_code == 302, authorized.text
    location = authorized.headers["location"]
    page = await http.get(location)
    assert page.status_code == 200
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text)
    assert csrf
    return {
        "client_id": client,
        "verifier": verifier,
        "location": location,
        "csrf": csrf[1],
        "params": params,
    }


async def finish(
    http: httpx.AsyncClient, flow: dict[str, Any], scopes: str, base: str = BASE
) -> dict[str, Any]:
    approved = await http.post(
        flow["location"],
        data={
            "username": "owner",
            "password": "synthetic-password",
            "csrf": flow["csrf"],
            "action": "allow",
            **{"scope_" + s: "true" for s in scopes.split()},
        },
    )
    assert approved.status_code == 200, approved.text
    assert 'class="agent-permissions"' in approved.text
    flow["consent_page"] = approved.text
    approved = await http.post(
        flow["location"],
        data={
            "csrf": flow["csrf"],
            "action": "allow",
            **{"scope_" + s: "true" for s in scopes.split()},
        },
    )
    query = parse_qs(urlsplit(callback_target(approved)).query)
    assert query["state"] == ["state-123"] and query["iss"] == [base + "/shijhon/agents"]
    exchange = {
        "grant_type": "authorization_code",
        "client_id": flow["client_id"],
        "code": query["code"][0],
        "code_verifier": flow["verifier"],
        "redirect_uri": "http://127.0.0.1/callback",
        "resource": base + "/shijhon/mcp",
    }
    tokens = await http.post(base + "/shijhon/agents/token", data=exchange)
    assert tokens.status_code == 200, tokens.text
    return {**tokens.json(), "exchange": exchange, "client_id": flow["client_id"]}


async def call(http: httpx.AsyncClient, token: str, tool: str, args: dict[str, Any] | None = None):
    reply = await http.post(
        "/shijhon/mcp",
        headers={
            "authorization": "Bearer " + token,
            "accept": "application/json, text/event-stream",
            "mcp-protocol-version": "2025-11-25",
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": args or {}},
        },
    )
    assert reply.status_code == 200, reply.text
    data = reply.json()
    assert "result" in data, data
    return data["result"]["structuredContent"]


@pytest.mark.parametrize(
    "value",
    [
        "http://remote.invalid",
        "https://u:p@host.invalid",
        "https://host.invalid/?key=x",
        "https://host.invalid/#x",
        "https://host.invalid/music",
    ],
)
def test_public_identity_refuses_insecure_or_credential_urls(value: str) -> None:
    with pytest.raises(ValueError):
        AgentSettings(public_url=value)


def test_browser_form_origin_and_private_callback_handoff(tmp_path: Path) -> None:
    async def run() -> None:
        async with app_at(tmp_path / "db") as (app, http):
            flow = await begin(http)
            page = await http.get(flow["location"])
            assert page.headers["referrer-policy"] == "same-origin"
            assert "form-action 'self';" in page.headers["content-security-policy"]
            form = {"csrf": flow["csrf"], "action": "deny"}
            for origin in ("null", "https://else.invalid"):
                refused = await http.post(flow["location"], data=form, headers={"origin": origin})
                assert refused.status_code == 403
            response = await http.post(flow["location"], data=form, headers={"origin": BASE})
            # Every page of the connection has the dashboard's look: its stylesheet is
            # found from the page's own address (the error page and the handoff page too).
            for shown in (page, refused, response):
                sheet = re.search(r'href="([^"]*shijhon\.css)"', shown.text)
                assert sheet
                found = await http.get(urljoin(str(shown.url), sheet[1]))
                assert found.status_code == 200
                assert found.headers["content-type"].startswith("text/css")
            target = urlsplit(callback_target(response))
            assert target.scheme == "http" and target.netloc == "127.0.0.1"
            assert parse_qs(target.query) == {
                "error": ["access_denied"],
                "iss": [ISSUER],
                "state": ["state-123"],
            }
            assert response.headers["referrer-policy"] == "no-referrer"
            assert response.headers["cache-control"] == "no-store"
            assert "form-action 'self';" in response.headers["content-security-policy"]
            assert "<form" not in response.text and "<input" not in response.text
            assert "Max-Age=0" in response.headers["set-cookie"]
            app.service.client.login.assert_not_awaited()

    anyio.run(run)


def test_discovery_consent_pkce_resource_and_legacy_key_boundaries(tmp_path: Path) -> None:
    async def run() -> None:
        async with app_at(tmp_path / "db") as (app, http):
            denied = await http.post("/shijhon/mcp", json={})
            assert denied.status_code == 401
            assert (
                "/.well-known/oauth-protected-resource/shijhon/mcp"
                in denied.headers["www-authenticate"]
            )
            metadata = await http.get("/.well-known/oauth-authorization-server/shijhon/agents")
            assert metadata.json()["issuer"] == ISSUER
            assert metadata.json()["authorization_response_iss_parameter_supported"] is True
            assert metadata.json()["code_challenge_methods_supported"] == ["S256"]
            resource = await http.get("/.well-known/oauth-protected-resource/shijhon/mcp")
            assert set(resource.json()["scopes_supported"]) == set(SCOPES)
            flow = await begin(http)
            bad = await http.post(flow["location"], data={"action": "allow"})
            assert bad.status_code == 403
            app.service.client.login.assert_not_awaited()
            assert (
                await http.get(
                    ISSUER + "/authorize",
                    params={**flow["params"], "resource": "https://else.invalid/mcp"},
                )
            ).status_code == 400
            assert (
                await http.get(
                    ISSUER + "/authorize",
                    params={**flow["params"], "redirect_uri": "http://127.0.0.1/other"},
                )
            ).status_code == 400
            token = await finish(http, flow, "create status library")
            replay = await http.post(ISSUER + "/token", data=token["exchange"])
            assert replay.status_code == 400
            wrong_resource = await http.post(
                ISSUER + "/token", data={**token["exchange"], "resource": "https://else.invalid"}
            )
            assert wrong_resource.status_code == 400
            legacy = await app.service.requests.mint(
                "owner", "Old key", history=False, library=False
            )
            denied = await http.post(
                "/shijhon/mcp", headers={"authorization": "Bearer " + legacy}, json={}
            )
            assert denied.status_code == 401
            code_row = await app.oauth.store.fetchone("SELECT count(*) AS n FROM agent_oauth_codes")
            assert code_row["n"] == 0
            rows = await app.oauth.store.fetchall("SELECT id FROM agent_oauth_tokens")
            assert token["access_token"] not in json.dumps([dict(r) for r in rows])

    anyio.run(run)


def test_missing_ai_does_not_block_reads_or_ordered_creation_and_refresh_keeps_owner(
    tmp_path: Path,
) -> None:
    async def run() -> None:
        async with app_at(tmp_path / "db") as (app, http):
            flow = await begin(http)
            tokens = await finish(http, flow, "create status library")
            raw = tokens["access_token"]
            capabilities = await call(http, raw, "get_capabilities")
            assert capabilities["features"]["library"]["ready"]
            assert capabilities["features"]["agent_curated_playlist"]["ready"]
            assert not capabilities["features"]["description_playlist"]["ready"]
            # Navidrome's own plays are the history by default: nothing to set up.
            assert capabilities["features"]["listening_history"]["configured"]
            assert capabilities["sources"]["listening_history"]["chosen"] == "navidrome"
            assert "native-secret" not in json.dumps(capabilities)
            app.service.client.call = AsyncMock(
                return_value={
                    "searchResult3": {
                        "song": [
                            {"id": "song", "title": "First Lantern", "path": "/private/audio.flac"}
                        ]
                    }
                }
            )
            library = await call(http, raw, "search_library")
            assert library["tracks"] == [{"id": "song", "title": "First Lantern"}]
            missing = await call(
                http,
                raw,
                "create_playlist",
                {"idempotency_key": "description-test", "request": {"prompt": "quiet music"}},
            )
            assert missing["error"]["code"] == "setup_required"
            assert missing["error"]["missing_configuration"] == ["server_ai"]
            payload = {
                "idempotency_key": "ordered-test",
                "request": {
                    "name": "Lanterns",
                    "count": 1,
                    "tracks": [{"artist": "Glass Orchard", "title": "First Lantern"}],
                },
            }
            created = await call(http, raw, "create_playlist", payload)
            assert created["ok"], created
            ident = created["request"]["id"]
            refresh = {
                "grant_type": "refresh_token",
                "client_id": tokens["client_id"],
                "refresh_token": tokens["refresh_token"],
                "resource": RESOURCE,
            }
            reply = await http.post(ISSUER + "/token", data=refresh)
            assert reply.status_code == 200, reply.text
            new = reply.json()["access_token"]
            status = await call(http, new, "get_playlist_request", {"request_id": ident})
            assert status["request"]["id"] == ident
            replay = await call(http, new, "create_playlist", payload)
            assert replay["request"]["id"] == ident and not replay["created"]
            assert await app.oauth.verify_token(raw) is None
            # An immediate retry recovers the same credentials and keeps scheduled work alive.
            retry = await http.post(ISSUER + "/token", data=refresh)
            assert retry.status_code == 200 and retry.json() == reply.json()
            assert await app.oauth.verify_token(new)

    anyio.run(run)


def test_scope_reduction_and_revocation_during_native_validation(tmp_path: Path) -> None:
    async def run() -> None:
        async with app_at(tmp_path / "db") as (app, http):
            tokens = await finish(http, await begin(http, " ".join(SCOPES)), " ".join(SCOPES))
            refresh = {
                "grant_type": "refresh_token",
                "client_id": tokens["client_id"],
                "refresh_token": tokens["refresh_token"],
                "resource": RESOURCE,
            }
            reply = await http.post(ISSUER + "/token", data={**refresh, "scope": "status"})
            assert reply.status_code == 200
            raw = reply.json()["access_token"]
            denied = await call(http, raw, "search_library")
            assert denied["error"]["code"] == "permission_required"
            app.service.client.call.assert_not_called() if isinstance(
                app.service.client.call, AsyncMock
            ) else None
            token = await app.oauth.verify_token(raw)
            assert token and token.claims

            async def revoke(connection) -> None:
                await app.oauth.store.execute(
                    "UPDATE playlist_agent_tokens SET revoked=? WHERE id=?",
                    [time.time(), token.claims["grant_id"]],
                )

            app.service.client.validate = revoke
            assert await app.oauth.verify_token(raw) is None

    anyio.run(run)


def test_concurrent_preloaded_refreshes_return_the_same_replacement(tmp_path: Path) -> None:
    async def run() -> None:
        async with app_at(tmp_path / "db") as (app, http):
            tokens = await finish(http, await begin(http), "create status library")
            client = await app.oauth.get_client(tokens["client_id"])
            first = await app.oauth.load_refresh_token(client, tokens["refresh_token"])
            concurrent = await app.oauth.load_refresh_token(client, tokens["refresh_token"])
            assert first and concurrent
            replacements = []

            async def exchange(credential):
                replacements.append(
                    await app.oauth.exchange_refresh_token(client, credential, credential.scopes)
                )

            async with anyio.create_task_group() as group:
                group.start_soon(exchange, first)
                group.start_soon(exchange, concurrent)
            assert len(replacements) == 2 and replacements[0] == replacements[1]
            assert await app.oauth.verify_token(replacements[0].access_token)
            rows = await app.oauth.store.fetchall("SELECT kind,used FROM agent_oauth_tokens")
            assert sorted((r["kind"], bool(r["used"])) for r in rows) == [
                ("access", False),
                ("refresh", False),
                ("refresh", True),
            ]

    anyio.run(run)


def test_idempotent_replay_recovers_after_ai_is_removed(tmp_path: Path) -> None:
    async def run() -> None:
        async with app_at(tmp_path / "db") as (app, http):
            tokens = await finish(http, await begin(http), "create status library")
            connection = await app.service.repo.connection("owner")
            await app.service.repo.connect(
                connection.model_copy(
                    update={
                        "backend": "api",
                        "endpoint": "https://model.invalid/v1",
                        "model": "synthetic",
                    }
                )
            )
            args = {"idempotency_key": "lost-description", "request": {"prompt": "Quiet music"}}
            first = await call(http, tokens["access_token"], "create_playlist", args)
            assert first["created"]
            await app.service.repo.connect(connection)
            recovered = await call(http, tokens["access_token"], "create_playlist", args)
            assert recovered["ok"] and not recovered["created"]
            assert recovered["request"]["id"] == first["request"]["id"]

    anyio.run(run)


def test_new_agent_connection_defaults_to_shared_ai_even_for_admin(tmp_path: Path) -> None:
    async def run() -> None:
        async with app_at(tmp_path / "db") as (app, http):
            await app.service.repo.disconnect("owner", "owner")
            tokens = await finish(http, await begin(http), "create status library")
            assert tokens["access_token"]
            saved = await app.service.connection("owner")
            assert saved.use_shared_ai and saved.backend == "none"

    anyio.run(run)


def test_mcp_settings_only_change_personal_approved_model(tmp_path: Path) -> None:
    async def run() -> None:
        async with app_at(tmp_path / "db") as (app, http):
            scopes = "create status settings"
            tokens = await finish(http, await begin(http, scopes), scopes)
            token = tokens["access_token"]
            capabilities = await call(http, token, "get_capabilities")
            choices = capabilities["features"]["connection_choices"]
            assert choices["permitted"] and not choices["configured"] and not choices["ready"]
            missing = await call(
                http, token, "configure_playlist_connection", {"choices": {"model": "synthetic-v2"}}
            )
            assert missing["error"]["code"] == "setup_required"
            connection = await app.service.repo.connection("owner")
            assert connection
            connection = connection.model_copy(
                update={
                    "backend": "api",
                    "endpoint": "https://model.invalid/v1",
                    "model": "synthetic",
                    "history_user": "synthetic-listener",
                    "history_key": SecretStr("synthetic-history-key"),
                }
            )
            await app.service.configure_shared_ai(connection, allowed_models=["synthetic-v2"])
            await app.service.repo.connect(connection.model_copy(update={"use_shared_ai": True}))
            connection = await app.service.connection("owner")
            host = await app.service.repo.shared_ai()
            store = app.service.repo.store
            await store.execute(
                "INSERT INTO playlist_listens(owner,at,artist,title,album) VALUES (?,?,?,?,?)",
                ["owner", 123, "Glass Orchard", "First Lantern", "Small Lights"],
            )
            mix = await app.service.repo.create("owner", Definition(name="Existing weekly mix"))
            await store.execute("UPDATE playlist_mixes SET enabled=1 WHERE id=?", [mix])
            listens = [dict(row) for row in await store.fetchall("SELECT * FROM playlist_listens")]
            mixes = [dict(row) for row in await store.fetchall("SELECT * FROM playlist_mixes")]
            assert mixes[0]["enabled"] == 1
            unpermitted = await finish(http, await begin(http, "create status"), "create status")
            denied = await call(
                http,
                unpermitted["access_token"],
                "configure_playlist_connection",
                {"choices": {"model": "synthetic-v2"}},
            )
            assert denied["error"]["code"] == "permission_required"
            changed = await call(
                http, token, "configure_playlist_connection", {"choices": {"model": "synthetic-v2"}}
            )
            assert changed["updated"] == ["model"]
            assert changed["capabilities"]["features"]["connection_choices"]["ready"]
            assert await app.service.repo.connection("owner") == connection
            assert (await app.service.repo.ai_preferences("owner")).model == "synthetic-v2"
            assert await app.service.repo.shared_ai() == host

            async def rpc(method: str, params: dict[str, Any]) -> dict[str, Any]:
                response = await http.post(
                    "/shijhon/mcp",
                    headers={
                        "authorization": "Bearer " + token,
                        "accept": "application/json, text/event-stream",
                        "mcp-protocol-version": "2025-11-25",
                    },
                    json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                )
                assert response.status_code == 200
                return response.json()["result"]

            tools = (await rpc("tools/list", {}))["tools"]
            model_tool = next(t for t in tools if t["name"] == "configure_playlist_connection")
            assert "history_user" not in json.dumps(model_tool["inputSchema"])
            for values in ({}, {"model": "synthetic-v3", "history_user": "another-listener"}):
                rejected = await rpc(
                    "tools/call",
                    {"name": "configure_playlist_connection", "arguments": {"choices": values}},
                )
                assert rejected["isError"]
            assert await app.service.repo.connection("owner") == connection
            assert (await app.service.repo.ai_preferences("owner")).model == "synthetic-v2"
            assert await app.service.repo.shared_ai() == host
            reset = await call(
                http, token, "configure_playlist_connection", {"choices": {"model": ""}}
            )
            assert reset["ok"] and (await app.service.repo.ai_preferences("owner")).model == ""
            assert [
                dict(r) for r in await store.fetchall("SELECT * FROM playlist_listens")
            ] == listens
            assert [dict(r) for r in await store.fetchall("SELECT * FROM playlist_mixes")] == mixes

    anyio.run(run)


def test_an_agent_sign_in_after_a_password_change_ends_dashboard_sessions(
    tmp_path: Path,
) -> None:
    """An agent's sign-in renews the account's saved sign-in like a dashboard sign-in. With
    the same password (the same token epoch) the person's dashboard sessions stay; once
    Navidrome's epoch has risen (a password change), it ends them, and nobody else's. The
    grants of connected agents stay: they are revoked on their own."""
    from shijhon.dashboard.auth import Sessions
    from tests.unit.test_sign_in_epochs import native_token

    async def run() -> None:
        async with app_at(tmp_path / "db") as (app, http):
            login = app.service.client.login
            answer = dict(login.return_value)
            login.return_value = {**answer, "token": native_token({"uid": "owner"})}
            first = await finish(http, await begin(http), "create status library")
            sessions = Sessions(app.service.repo.store)
            browser, _ = await sessions.create("owner", "owner")
            other, _ = await sessions.create("someone", "someone-id")
            await finish(http, await begin(http), "create status library")
            assert await sessions.get(browser) is not None
            login.return_value = {
                **answer,
                "subsonicToken": "after-change",
                "token": native_token({"uid": "owner", "ep": 1}),
            }
            await finish(http, await begin(http), "create status library")
            assert await sessions.get(browser) is None
            assert await sessions.get(other) is not None
            saved = await app.service.repo.connection("owner")
            assert saved is not None and saved.epoch == 1
            assert saved.token.get_secret_value() == "after-change"
            assert (await call(http, first["access_token"], "get_capabilities"))["features"]

    anyio.run(run)


def test_additional_consent_preserves_requests_and_permission_removal_is_effective(
    tmp_path: Path,
) -> None:
    async def run() -> None:
        async with app_at(tmp_path / "db") as (app, http):
            first = await finish(http, await begin(http, "create status"), "create status")
            original = await app.oauth.verify_token(first["access_token"])
            args = {
                "idempotency_key": "reauth-playlist",
                "request": {
                    "name": "Lantern",
                    "count": 1,
                    "tracks": [{"artist": "Glass Orchard", "title": "First Lantern"}],
                },
            }
            created = await call(http, first["access_token"], "create_playlist", args)
            assert created["ok"]
            expanded = "create status library"
            second = await finish(
                http,
                await begin(http, expanded, first["client_id"]),
                expanded,
            )
            current = await app.oauth.verify_token(second["access_token"])
            assert current.claims["grant_id"] == original.claims["grant_id"]
            status = await call(
                http,
                second["access_token"],
                "get_playlist_request",
                {
                    "request_id": created["request"]["id"],
                },
            )
            assert status["request"]["id"] == created["request"]["id"]
            # Permission removal must affect outstanding credentials as soon as
            # consent changes, including before an old credential expires.
            await app.oauth.store.execute(
                "UPDATE playlist_agent_tokens SET scopes=? WHERE id=?",
                [
                    json.dumps(["create", "status"]),
                    current.claims["grant_id"],
                ],
            )
            reduced = await app.oauth.verify_token(second["access_token"])
            assert "library" not in reduced.scopes
            denied = await call(http, second["access_token"], "search_library")
            assert denied["error"]["missing_permissions"] == ["library"]
            await app.oauth.store.execute(
                "UPDATE playlist_agent_tokens SET scopes=? WHERE id=?",
                [json.dumps(["status"]), current.claims["grant_id"]],
            )
            readable = await call(
                http,
                second["access_token"],
                "get_playlist_request",
                {
                    "request_id": created["request"]["id"],
                },
            )
            assert readable["ok"] and readable["request"]["id"] == created["request"]["id"]
            count = await app.oauth.store.fetchone(
                "SELECT count(*) AS n FROM playlist_agent_tokens"
            )
            assert count["n"] == 1

    anyio.run(run)


def test_browser_preflight_registration_recovery_and_pending_resource_binding(
    tmp_path: Path,
) -> None:
    async def run() -> None:
        async with app_at(tmp_path / "db") as (app, http):
            preflight = await http.options(
                ISSUER + "/token",
                headers={
                    "origin": "https://client.invalid",
                    "access-control-request-method": "POST",
                    "access-control-request-headers": "authorization,content-type",
                },
            )
            assert preflight.status_code == 200
            assert preflight.headers["access-control-allow-origin"] == "*"
            flow = await begin(http)
            raw_flow = parse_qs(urlsplit(flow["location"]).query)["flow"][0]
            other = OAuth(app.service, "https://changed.invalid")
            with pytest.raises(RequestError, match="address changed"):
                await other.approve(raw_flow, "owner", ["create"])
            client = await app.oauth.get_client(flow["client_id"])
            # A client with a pending flow is preserved while abandoned anonymous
            # registrations can be replaced, so the storage bound cannot be exhausted forever.
            async with app.oauth.store.transaction() as db:
                for i in range(511):
                    data = client.model_copy(update={"client_id": f"abandoned-{i}"})
                    await db.execute(
                        "INSERT INTO agent_oauth_clients VALUES (?,?,?)",
                        [data.client_id, data.model_dump_json(), 1],
                    )
            await app.oauth.register_client(client.model_copy(update={"client_id": "replacement"}))
            assert await app.oauth.get_client("replacement")
            assert await app.oauth.get_client(flow["client_id"])
            count = await app.oauth.store.fetchone("SELECT count(*) AS n FROM agent_oauth_clients")
            assert count["n"] == 512

    anyio.run(run)


def test_an_agent_forgets_learned_edits_of_its_own_request_with_create_permission(
    tmp_path: Path,
) -> None:
    async def run() -> None:
        async with app_at(tmp_path / "db") as (app, http):
            tokens = await finish(http, await begin(http, "create status"), "create status")
            token = tokens["access_token"]
            created = await call(
                http,
                token,
                "create_playlist",
                {
                    "idempotency_key": "forget-edits",
                    "request": {
                        "name": "Lantern",
                        "count": 1,
                        "tracks": [{"artist": "Glass Orchard", "title": "First Lantern"}],
                    },
                },
            )
            ident = created["request"]["id"]
            store = app.service.repo.store
            songs = [
                Track(id=f"s-{i}", artist="Glass Orchard", title=f"Lantern {i}") for i in range(3)
            ]
            await owner_edits.remember(store, ident, "run-1", songs[:2], songs[2:])

            async def remembered() -> int:
                row = await store.fetchone("SELECT count(*) AS n FROM playlist_edits")
                return int(row["n"])

            forget = {"request_id": ident, "action": "forget_edits"}
            # Another connection of the same account sees it too, with what was learned.
            other = await finish(http, await begin(http, "create status"), "create status")
            seen = await call(
                http, other["access_token"], "get_playlist_request", {"request_id": ident}
            )
            assert seen["request"]["made_by"] == "another_agent"
            assert "user_edits" not in seen["request"]  # needs library permission
            own = await call(http, token, "get_playlist_request", {"request_id": ident})
            assert own["request"]["user_edits"]["remembered"] == {"removed": 2, "added": 1}
            assert await remembered() == 3
            # It is a change, so read-only permission is not enough.
            grant = (await app.oauth.verify_token(token)).claims["grant_id"]
            scopes = "UPDATE playlist_agent_tokens SET scopes=? WHERE id=?"
            await app.oauth.store.execute(scopes, [json.dumps(["status"]), grant])
            denied = await call(http, token, "manage_playlist_refresh", forget)
            assert denied["error"]["code"] == "permission_required" and await remembered() == 3
            await app.oauth.store.execute(scopes, [json.dumps(["create", "status"]), grant])
            # With it, no history or library permission and no AI are needed.
            done = await call(http, token, "manage_playlist_refresh", forget)
            assert done["ok"] and done["forgotten"] == 3 and done["request"]["id"] == ident
            assert await remembered() == 0
            again = await call(http, token, "manage_playlist_refresh", forget)
            assert again["ok"] and again["forgotten"] == 0

    anyio.run(run)


@pytest.mark.parametrize("action", ["pause", "retry"])
def test_revocation_while_waiting_for_the_change_lock_is_rechecked(
    tmp_path: Path, action: str
) -> None:
    async def run() -> None:
        async with app_at(tmp_path / "db") as (app, http):
            tokens = await finish(http, await begin(http), "create status library")
            token = await app.oauth.verify_token(tokens["access_token"])
            args = {
                "idempotency_key": "lock-revoke",
                "request": {
                    "name": "Lantern",
                    "count": 1,
                    "tracks": [{"artist": "Glass Orchard", "title": "First Lantern"}],
                },
            }
            created = await call(http, tokens["access_token"], "create_playlist", args)
            assert created["ok"]
            entered, opened = anyio.Event(), anyio.Event()

            class Gate:
                async def acquire(self):
                    entered.set()
                    await opened.wait()

                def release(self):
                    pass

            app.service.changes = Gate()
            result = {}

            async def waiting() -> None:
                arguments = {"request_id": created["request"]["id"]}
                tool = "retry_playlist_request"
                if action == "pause":
                    tool = "manage_playlist_refresh"
                    arguments["action"] = action
                result.update(await call(http, tokens["access_token"], tool, arguments))

            async with anyio.create_task_group() as tasks:
                tasks.start_soon(waiting)
                await entered.wait()
                await app.oauth.store.execute(
                    "UPDATE playlist_agent_tokens SET revoked=? WHERE id=?",
                    [time.time(), token.claims["grant_id"]],
                )
                opened.set()
            assert result["error"]["code"] == "authentication_required"

    anyio.run(run)


def test_a_change_behind_a_long_publication_is_refused_unchanged_and_reads_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A publication can hold the playlist changes for minutes. A change waiting behind it
    is told, before anything changed, to send the same call again; status and capabilities
    answer meanwhile. Over MCP and over HTTP."""
    monkeypatch.setattr("shijhon.playlists.service.BUSY_SECONDS", 0.2)

    def creation(key: str) -> dict[str, Any]:
        return {
            "idempotency_key": key,
            "request": {
                "name": "Lantern",
                "count": 1,
                "tracks": [{"artist": "Glass Orchard", "title": "First Lantern"}],
            },
        }

    async def run() -> None:
        async with app_at(tmp_path / "db") as (app, http):
            tokens = await finish(http, await begin(http), "create status")
            token = tokens["access_token"]
            first = await call(http, token, "create_playlist", creation("before-busy"))
            ident = first["request"]["id"]
            api = httpx.AsyncClient(
                transport=httpx.ASGITransport(Starlette(routes=API(lambda: app.service).routes())),
                base_url="https://test.invalid",
            )
            headers = {"authorization": "Bearer " + token}
            held, finished = anyio.Event(), anyio.Event()

            async def publication() -> None:  # holds the changes, as a publication does
                async with app.service.changes:
                    held.set()
                    await finished.wait()

            async with api, anyio.create_task_group() as tasks:
                tasks.start_soon(publication)
                await held.wait()
                busy = await call(http, token, "create_playlist", creation("behind-busy"))
                added = await call(
                    http,
                    token,
                    "add_playlist_tracks",
                    {
                        "request_id": ident,
                        "idempotency_key": "behind-add-busy",
                        "tracks": [{"artist": "Quill & Marrow", "title": "Unheard"}],
                    },
                )
                status = await call(http, token, "get_playlist_request", {"request_id": ident})
                capabilities = await call(http, token, "get_capabilities")
                refused = await api.post(
                    "/api/playlists/requests",
                    headers={**headers, "idempotency-key": "behind-http-busy"},
                    json=creation("unused-busy")["request"],
                )
                read = await api.get("/api/playlists/requests/" + ident, headers=headers)
                finished.set()
            for answer in (busy, added):
                assert answer["ok"] is False
                assert answer["error"]["code"] == "temporarily_unavailable"
                assert "nothing was changed" in answer["error"]["message"]
                assert "same idempotency key" in answer["error"]["message"]
            assert status["ok"] and status["request"]["id"] == ident
            assert capabilities["ok"]
            assert refused.status_code == 503 and refused.headers["retry-after"] == "30"
            assert "nothing was changed" in refused.json()["error"]
            assert read.status_code == 200 and read.json()["id"] == ident
            rows = await app.service.repo.store.fetchall("SELECT id FROM playlist_requests")
            assert [row["id"] for row in rows] == [ident]
            again = await call(http, token, "create_playlist", creation("behind-busy"))
            assert again["ok"] and again["created"]

    anyio.run(run)


@pytest.mark.parametrize("change_settings", [False, True])
def test_access_verification_accepts_only_credential_refreshes(tmp_path: Path, change_settings):
    async def run():
        async with app_at(tmp_path / "db") as (app, http):
            tokens = await finish(http, await begin(http), "create status library")

            async def rotate(connection):
                await app.service.repo.connect(
                    connection.model_copy(
                        update={"history_user": "different-listener"}
                        if change_settings
                        else {"token": SecretStr("refreshed-secret"), "salt": SecretStr("new-salt")}
                    )
                )

            app.service.client.validate.side_effect = rotate
            verified = await app.oauth.verify_token(tokens["access_token"])
            assert bool(verified) is not change_settings

    anyio.run(run)


@pytest.mark.parametrize("change_settings", [False, True])
def test_history_read_survives_native_signin_but_refuses_changed_settings(
    tmp_path: Path, change_settings
):
    async def run():
        async with app_at(tmp_path / "db") as (app, http):
            tokens = await finish(http, await begin(http, "history"), "history")
            connection = await app.service.repo.connection("owner")
            await app.service.repo.connect(
                connection.model_copy(
                    update={"history_user": "invented-listener", "history_key": SecretStr("key")}
                )
            )

            async def sync(connection, **kwargs):
                await app.service.repo.connect(
                    connection.model_copy(
                        update={"history_user": "different-listener"}
                        if change_settings
                        else {"token": SecretStr("refreshed-secret"), "salt": SecretStr("new-salt")}
                    )
                )
                return [{"artist": "Glass Orchard", "title": "First Light", "at": time.time()}], {}

            app.service.history.sync = AsyncMock(side_effect=sync)
            result = await call(http, tokens["access_token"], "get_listening_history", {"limit": 5})
            if change_settings:
                assert not result["ok"]
                assert "history connection changed" in result["error"]["message"]
            else:
                assert result["ok"], result
                assert "Glass Orchard" in json.dumps(result)

    anyio.run(run)


def test_an_agent_adds_tracks_to_its_own_explicit_playlist(tmp_path: Path) -> None:
    async def run() -> None:
        async with app_at(tmp_path / "db") as (app, http):
            tokens = await finish(http, await begin(http, "create status"), "create status")
            token = tokens["access_token"]
            capabilities = await call(http, token, "get_capabilities")
            curated = capabilities["features"]["agent_curated_playlist"]
            assert "add_playlist_tracks" in curated["tools"]
            created = await call(
                http,
                token,
                "create_playlist",
                {
                    "idempotency_key": "add-tracks",
                    "request": {
                        "name": "Lantern",
                        "count": 2,
                        "tracks": [
                            {"artist": "Glass Orchard", "title": "First Lantern"},
                            {"artist": "Quill & Marrow", "title": "Unheard"},
                        ],
                    },
                },
            )
            ident = created["request"]["id"]
            run_id = created["request"]["run"]
            report = [
                {"position": 1, "outcome": "library"},
                {"position": 2, "outcome": "unresolved", "reason": "not_found"},
            ]
            await app.service.repo.update(
                run_id, "published", {"selected": [], "curation": {"tracks": report}}
            )
            status = await call(http, token, "get_playlist_request", {"request_id": ident})
            assert status["request"]["resolution"]["unresolved"] == 1
            args = {
                "request_id": ident,
                "idempotency_key": "add-tracks-1",
                "tracks": [{"artist": "Paper Sky", "title": "Night Light", "replaces": 2}],
            }
            # Another account's playlist is not found.
            await app.service.repo.connect(connected("another-owner"))
            elsewhere = await app.service.repo.create("another-owner", Definition())
            denied = await call(
                http, token, "add_playlist_tracks", {**args, "request_id": elsewhere}
            )
            assert denied["error"]["code"] == "not_found"
            grant = (await app.oauth.verify_token(token)).claims["grant_id"]
            scopes = "UPDATE playlist_agent_tokens SET scopes=? WHERE id=?"
            await app.oauth.store.execute(scopes, [json.dumps(["status"]), grant])
            denied = await call(http, token, "add_playlist_tracks", args)
            assert denied["error"]["code"] == "permission_required"
            await app.oauth.store.execute(scopes, [json.dumps(["create", "status"]), grant])
            added = await call(http, token, "add_playlist_tracks", args)
            assert added["ok"] and added["added"], added
            assert added["request"]["state"] == "queued"
            assert len(await app.service.repo.runs(ident)) == 2
            mix = await app.service.repo.mix(ident, "owner")
            titles = [t["title"] for t in json.loads(mix["definition"])["tracks"]]
            assert titles == ["First Lantern", "Night Light"]
            replay = await call(http, token, "add_playlist_tracks", args)
            assert replay["ok"] and not replay["added"]
            bad = {**args, "idempotency_key": "add-tracks-2"}
            bad["tracks"] = [{"artist": "A", "title": "B", "replaces": 2}] * 2
            refused = await call(http, token, "add_playlist_tracks", bad)
            assert not refused["ok"]

    anyio.run(run)

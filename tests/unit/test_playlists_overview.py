"""The Playlists page's one list of the account's Shijhon playlists, however they were made,
and Describe a playlist offered only with a usable server AI. Invented accounts, agents and
music; no Navidrome (the service account is never asked)."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr

from shijhon.access import Principal
from shijhon.app import ShijhonApp
from shijhon.config import load_settings
from shijhon.dashboard.auth import Session
from shijhon.dashboard.playlist_requests import Pages as RequestPages
from shijhon.dashboard.playlists import Pages as PlaylistPages
from shijhon.playlists.model import Connection, Definition, PlaylistError
from shijhon.playlists.requests import digest
from shijhon.playlists.service import Playlists

pytestmark = pytest.mark.anyio

OWNER = "listener-id"


@pytest.fixture(autouse=True)
def _no_ambient_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.upper().startswith("SHIJHON_"):
            monkeypatch.delenv(name)


def person(admin: bool) -> Session:
    principal = Principal(OWNER, "listener", admin, frozenset({1}))
    return Session("hash", "listener", "csrf", 9_999_999_999, OWNER, principal)


def connection(**ai: Any) -> Connection:
    return Connection(
        user_id=OWNER,
        username="listener",
        token=SecretStr("t"),
        salt=SecretStr("s"),
        use_shared_ai=True,
        **ai,
    )


async def started(tmp_path: Path) -> tuple[ShijhonApp, Playlists]:
    app = ShijhonApp(
        load_settings(
            None,
            state_dir=tmp_path / "state",
            navidrome={"url": "http://127.0.0.1:9", "library_path": tmp_path},
        )
    )
    await app.startup()
    service = app.services.playlists if app.services else None
    assert service is not None
    service.client.validate = AsyncMock()  # (Navidrome's checks of the account)
    service.client.principal = AsyncMock(return_value=Principal(OWNER, "listener", False, set()))
    return app, service


async def server_ai(service: Playlists) -> None:
    configured = connection(backend="api", endpoint="https://model.invalid/v1", model="invented")
    await service.repo.save_shared_ai(configured, allowed_models=[])


async def made(
    service: Playlists, mode: str, name: str, state: str, *, creator: str | None = None, **data: Any
) -> str:
    """A playlist of ``mode`` with one run, as its maker leaves it."""
    store, library = service.repo.store, service.requests.library
    kinds: dict[str, dict[str, Any]] = {
        "prompt": {"brief": "quiet songs", "ai": True, "cadence": "manual"},
        "tracks": {
            "cadence": "manual",
            "tracks": [{"artist": "Glass Orchard", "title": f"Song {n}"} for n in range(12)],
        },
        "import": {"cadence": "manual", "review_before_publishing": True},
    }
    spec = Definition.model_validate(
        {"name": name, "mode": mode, "count": 12, **kinds.get(mode, {})}
    )
    ident = await service.repo.create(OWNER, spec)
    run = f"{ident}-run"
    await store.execute(
        "INSERT INTO playlist_runs(id,mix,created,state,data) VALUES (?,?,?,?,?)",
        [run, ident, time.time(), state, json.dumps(data)],
    )
    if mode in ("prompt", "tracks"):
        await store.execute(
            "INSERT INTO playlist_requests"
            "(id,owner,creator,library,request_key,input_hash,input,first_run,scopes)"
            " VALUES (?,?,?,?,?,'h','{}',?,'[]')",
            [ident, OWNER, creator or "", library, f"key-{ident}", run],
        )
    elif mode == "import":
        await store.execute(
            "INSERT INTO playlist_imports(id,owner,library,request_key,input_hash,input)"
            " VALUES (?,?,?,?,'h','{}')",
            [ident, OWNER, library, f"key-{ident}"],
        )
    return ident


async def page(app: ShijhonApp, session: Session) -> str:
    response = await PlaylistPages(app.dashboard).render(session)
    assert response.status_code == 200
    return bytes(response.body).decode()


async def describe(app: ShijhonApp, session: Session) -> str:
    response = await RequestPages(app.dashboard).render(session)
    assert response.status_code == 200
    return bytes(response.body).decode()


def row(html: str, name: str) -> str:
    listed = html[html.index('id="yours"') :]
    found = listed[listed.index(f">{name}</a>") :]
    return found[: found.index("</li>")]


async def test_one_list_holds_every_playlist_with_how_it_was_made(tmp_path: Path) -> None:
    app, service = await started(tmp_path)
    try:
        await service.repo.connect(connection())
        grant = digest(
            await service.requests.mint(OWNER, "Invented agent", history=False, library=False)
        )
        mix = await made(service, "discovery", "Evening Finds", "published")
        await service.repo.store.execute("UPDATE playlist_mixes SET enabled=1 WHERE id=?", [mix])
        await made(service, "prompt", "Rainy Walk", "published")
        agent = await made(service, "tracks", "Agent Picks", "generating", creator=grant)
        await made(service, "prompt", "Asked Of Server AI", "preview", creator=grant)
        imported = await made(service, "import", "Old Favorites", "preview", skipped=2)
        # Another account's playlist is not listed.
        neighbor = connection().model_copy(update={"user_id": "neighbor", "username": "n"})
        await service.repo.connect(neighbor)
        await service.repo.create("neighbor", Definition(name="Not Yours"))

        html = await page(app, person(False))
        assert "Not Yours" not in html
        listed = html[html.index('id="yours"') :]
        # Newest first.
        names = ["Old Favorites", "Asked Of Server AI", "Agent Picks", "Rainy Walk"]
        assert [listed.index(f">{n}</a>") for n in names] == sorted(
            listed.index(f">{n}</a>") for n in names
        )
        assert "Discovery mix" in row(html, "Evening Finds")
        assert "Refreshes every week" in row(html, "Evening Finds")
        assert f'href="/shijhon/playlists/{mix}"' in html
        assert "Described" in row(html, "Rainy Walk")
        assert "agent" not in row(html, "Rainy Walk")
        picks = row(html, "Agent Picks")
        assert "Made by Invented agent" in picks and "Working on it" in picks
        assert f'href="/shijhon/playlists/describe/{agent}"' in html
        assert "Described · made by Invented agent" in row(html, "Asked Of Server AI")
        old = row(html, "Old Favorites")
        assert "Imported" in old and "2 not found" in old and "Ready to review" in old
        assert f'href="/shijhon/playlists/import/{imported}"' in html
        # Work is running: the list reads itself again.
        assert 'id="yours" aria-labelledby="yours-title" data-live data-running' in html
        assert 'src="/shijhon/static/progress.js"' in html
        # The discovery form is folded behind its card.
        assert '<details class="more-settings new-mix" id="new-mix">' in html
        assert 'data-opens="new-mix"' in html
        # The sub-pages no longer list them again.
        sub = await describe(app, person(False))
        assert "Rainy Walk" not in sub and 'href="/shijhon/playlists#yours"' in sub
    finally:
        await app.shutdown()


async def test_describe_is_offered_only_with_a_usable_server_ai(tmp_path: Path) -> None:
    app, service = await started(tmp_path)
    try:
        await service.repo.connect(connection())
        service.connection = AsyncMock(return_value=connection())  # (Navidrome's check)
        service.client.call = AsyncMock(side_effect=PlaylistError("Navidrome is down."))

        # None set up: one line instead of the form, no "Server AI" claimed, no card.
        listener = await describe(app, person(False))
        assert 'name="prompt"' not in listener
        assert "needs server AI, which isn't set up on this server." in listener
        assert "/shijhon/playlists#server-ai" not in listener
        admin = await describe(app, person(True))
        assert 'name="prompt"' not in admin
        assert 'href="/shijhon/playlists#server-ai">Set up server AI</a>' in admin
        overview = await page(app, person(False))
        assert "Server AI" not in overview and "No AI" not in overview
        assert "progress.js" not in overview  # (nothing is running)
        assert 'href="/shijhon/playlists/describe"><span' not in overview
        assert await service.describing(None, is_admin=False) == "missing"

        # Set up: the form, the card and the claim.
        await server_ai(service)
        assert await service.describing(None, is_admin=False) == "ready"
        assert 'name="prompt"' in await describe(app, person(False))
        overview = await page(app, person(False))
        assert "Connected as listener · Server AI</span>" in overview
        assert 'href="/shijhon/playlists/describe"><span' in overview

        # The account chose no AI: it is told how to choose server AI.
        await service.choose_ai_model(OWNER, "", use_shared_ai=False)
        own = await service.repo.connection(OWNER)
        assert await service.describing(own, is_admin=False) == "off"
        off = await describe(app, person(False))
        assert 'name="prompt"' not in off and "set to use no AI" in off
        assert "Connected as listener · No AI</span>" in await page(app, person(False))
    finally:
        await app.shutdown()


async def test_a_local_runner_counts_only_where_runners_are_allowed(tmp_path: Path) -> None:
    app, service = await started(tmp_path)
    try:
        runner = connection(backend="codex")
        await service.repo.save_shared_ai(runner, allowed_models=[])
        allowed = service.settings.allow_cli and service.settings.codex_command
        assert await service.describing(None, is_admin=True) == ("ready" if allowed else "missing")
        service.curator.settings = service.settings.model_copy(update={"allow_cli": False})
        assert await service.describing(None, is_admin=True) == "missing"
    finally:
        await app.shutdown()


async def test_agent_access_off_is_a_quiet_line_for_administrators_only(tmp_path: Path) -> None:
    app, service = await started(tmp_path)
    try:
        assert app.agents is None
        await service.repo.connect(connection())
        admin = await page(app, person(True))
        assert 'id="agents-title"' not in admin
        assert '<p class="field-help agent-note agent-off">' in admin
        listener = await page(app, person(False))
        assert 'id="agents-title"' not in listener and "agent-off" not in listener
        assert "An agent's sign-in also connects" not in listener
    finally:
        await app.shutdown()

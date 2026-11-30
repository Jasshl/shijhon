"""The optional capabilities Diagnostics gives the readiness check (review should-fix 6):
said only as far as they are known - a catalog never checked is not "answering", a saved
choice waits for a restart, and add-ons all resting are not "working"."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from shijhon.dashboard import diagnostics_pages
from shijhon.dashboard.diagnostics_pages import DiagnosticsPages

pytestmark = pytest.mark.anyio


def page(
    *,
    running: str = "addon",
    saved: str | None = None,
    catalog: bool = True,
    check: Any = None,
    resting: bool = False,
    health: tuple[str, ...] = ("ok",),
    monkeypatch: pytest.MonkeyPatch,
) -> Any:
    settings = SimpleNamespace(catalog=SimpleNamespace(kind=running))
    chosen = SimpleNamespace(catalog=SimpleNamespace(kind=saved or running))
    monkeypatch.setattr(diagnostics_pages, "effective", lambda *a, **k: (chosen, {}))
    addons = [SimpleNamespace(enabled=True, state=state) for state in health]

    async def stored() -> list[Any]:
        return addons

    async def all_saved() -> dict[str, Any]:
        return {}

    additions = SimpleNamespace(clock=lambda: 10.0, resting_until=20.0 if resting else 0.0)
    return SimpleNamespace(
        services=SimpleNamespace(
            catalog=object() if catalog else None,
            additions=additions,
            sources=SimpleNamespace(stored=stored),
        ),
        running=settings,
        host=SimpleNamespace(configured=settings, locked={}),
        saved=SimpleNamespace(all=all_saved),
        catalog_check=check,
        _catalog_only=lambda addon: False,
        _health=lambda addon: {"state": addon.state},
    )


async def states(fake: Any) -> tuple[str, str]:
    catalog, audio = await DiagnosticsPages.capabilities(fake)
    return catalog.state, audio.state


@pytest.mark.parametrize(
    ("given", "catalog"),
    [
        ({}, "unchecked"),  # connected, never checked: not "answering"
        ({"check": SimpleNamespace(ok=True)}, "on"),
        ({"check": SimpleNamespace(ok=False)}, "failing"),
        ({"check": SimpleNamespace(ok=True), "resting": True}, "failing"),
        ({"saved": "other"}, "awaiting restart"),
        ({"catalog": False}, "not connected"),
        ({"catalog": False, "running": "none"}, "off"),
    ],
)
async def test_the_catalogs_state(
    monkeypatch: pytest.MonkeyPatch, given: dict[str, Any], catalog: str
) -> None:
    assert (await states(page(monkeypatch=monkeypatch, **given)))[0] == catalog


@pytest.mark.parametrize(
    ("health", "audio"),
    [
        ((), "none"),
        (("ok", "cooling_down"), "ok"),
        (("cooling_down", "cooling_down"), "cooling down"),
        (("cooling_down", "not_checked"), "cooling down"),
        (("not_checked",), "not checked"),
        (("ok", "failing"), "attention"),
    ],
)
async def test_the_add_ons_audio(
    monkeypatch: pytest.MonkeyPatch, health: tuple[str, ...], audio: str
) -> None:
    assert (await states(page(monkeypatch=monkeypatch, health=health)))[1] == audio

"""Use the mix form with a keyboard and a narrow screen, without a live catalog."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from jinja2 import Environment, PackageLoader, StrictUndefined

from shijhon.playlists.presets import PRESETS, preset_definition

pw = pytest.importorskip("playwright.sync_api")
pytestmark = [pytest.mark.client]

STATIC = Path(__file__).parents[2] / "src/shijhon/dashboard/static"
ORIGIN = "http://dashboard.test"


def test_custom_mix_picker_preserves_pasted_and_chosen_music() -> None:
    env = Environment(
        loader=PackageLoader("shijhon.dashboard", "templates"),
        autoescape=True,
        undefined=StrictUndefined,
    )
    spec = preset_definition("on_repeat").model_dump()
    spec.update(seed_artists="", seed_songs="", exclude_genres="")
    html = env.from_string(
        """<!doctype html><link rel="stylesheet" href="/static/shijhon.css">
        {% from '_discovery.html' import rules with context %}
        <link rel="stylesheet" href="/static/songs.css">
        <script src="/static/songs.js" defer></script>
        <form><input type="hidden" name="csrf" value="page-1">
        {{ rules(spec, true) }}<button data-review-label="Create preview"
        data-direct-label="Publish">Publish</button></form>
        <script src="/static/playlists.js" defer></script>"""
    ).render(prefix="/here", preset_names=PRESETS, spec=spec)
    searches, previews = [], []

    def answer(route: Any) -> None:
        url = route.request.url
        if "/static/" in url:
            name = url.rsplit("/", 1)[1]
            if name in {"picker.css", "shijhon.css", "playlists.js", "songs.js", "songs.css"}:
                route.fulfill(path=STATIC / name)
            else:
                route.abort()
        elif "/songs/" in url:
            previews.append(url)
            route.fulfill(status=404)
        elif "/discovery/picker?" in url:
            searches.append((url, route.request.headers.get("x-shijhon-page")))
            route.fulfill(
                json={
                    "artists": [{"artist": "Tern", "value": "Tern", "source": "Collection"}],
                    "songs": [
                        {
                            "song": "Rivers",
                            "preview": "/here/songs/allowed",
                            "artist": "Tern",
                            "value": "Tern|Rivers",
                            "source": "Catalog",
                        }
                    ],
                    "warning": "",
                }
            )
        else:
            route.fulfill(body=html, content_type="text/html")

    with pw.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch()
        except pw.Error as exc:
            pytest.skip(f"Chromium is not installed for Playwright: {exc.message[:80]}")
        page = browser.new_page(viewport={"width": 320, "height": 700})
        page.set_default_timeout(3000)
        page.route("**/*", answer)
        page.goto(ORIGIN)
        try:
            query = page.locator("[data-query]")
            dial = page.locator('[name="unfamiliar_percent"]')
            assert query.is_hidden() and dial.is_disabled()
            page.locator('[name="preset"]').select_option("")
            assert query.is_visible() and dial.is_enabled()
            query.fill("Tern & friends")
            assert not searches
            query.press("Enter")
            added = page.locator('[data-kind="artists"]')
            added.click()
            assert searches == [
                (ORIGIN + "/here/discovery/picker?q=Tern%20%26%20friends", "page-1")
            ]
            assert not previews
            page.get_by_role("link", name="Play Rivers by Tern").click()
            page.get_by_text("Playback unavailable.", exact=False).wait_for()
            assert previews == [
                ORIGIN + "/here/songs/allowed/preview",
                ORIGIN + "/here/songs/allowed/preview?format=mp3",
            ]
            assert added.is_disabled()
            page.locator('[data-kind="songs"]').click()
            page.locator("[data-manual] summary").click()
            artists = page.locator('[name="seed_artists"]')
            assert artists.input_value() == "Tern"
            artists.fill("Tern\nThe Piano Birds")
            page.get_by_role("button", name="Remove Tern", exact=True).click()
            assert added.is_enabled() and artists.input_value() == "The Piano Birds"
            assert page.locator('[name="seed_songs"]').input_value() == "Tern|Rivers"
            page.locator('[name="review_before_publishing"]').check()
            assert page.locator("[data-review-label]").inner_text() == "Create preview"
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            query.clear()
            assert added.count() == 0
            page.locator('[name="preset"]').select_option("on_repeat")
            assert query.is_hidden() and artists.is_disabled() and dial.is_disabled()
        finally:
            browser.close()

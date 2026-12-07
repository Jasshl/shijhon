"""The dashboard: sign-in through Navidrome for its admins only, CSRF
on every form, settings pages generated from the definitions that take effect (or say they
wait for a restart), add-ons, appearance, and secrets that never appear in a response or a
log line."""

from __future__ import annotations

import calendar
import functools
import html
import importlib.metadata
import json
import logging
import re
import threading
import time
from collections.abc import Iterator
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from shijhon import __version__
from shijhon.access import AccessService, AccessUnavailable
from shijhon.config import AddonSettings
from shijhon.dashboard.core import SERVER_PAGES
from shijhon.dashboard.status import scan_time
from shijhon.delivery.netpolicy import PROJECT_URL, USER_AGENT
from shijhon.delivery.pacing import Limits
from shijhon.delivery.sources import StoredSource
from shijhon.log import quiet_libraries
from tests.conftest import NavidromeFactory
from tests.harness.addon_catalog import FakeCatalog
from tests.harness.dashboard import PATH, Browser, forms
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.navidrome import ADMIN_PASSWORD, ADMIN_USER
from tests.harness.replay import Replay

LISTENER, LISTENER_PASSWORD = "listener", "listener-password-for-tests"
HELPER, HELPER_PASSWORD = "helper", "helper-password-for-tests"
# Invented secrets: none of them may appear in a page, a redirect or a log line.
SECRET_KEY = "addonkey7f3a9e"  # in an add-on's URL
SECRET_KEY_2 = "addonkey2b81c0"
SECRET_TOKEN = "catalogtoken5b1e44"
SECRET_SETTING = "settingsecret9c4d2a"
SECRETS = (SECRET_KEY, SECRET_KEY_2, SECRET_TOKEN, SECRET_SETTING)
PAGES = {
    "addons": "Add-ons",
    "playback": "Playback",
    "catalog": "Catalog",
    "library": "Library",
    "cleanup": "Cleanup",
    "diagnostics": "Diagnostics",
    "appearance": "Appearance",
    "new-releases": "New releases",
}
QUALITY = {
    "key": "quality",
    "label": "Quality",
    "type": "select",
    "default": "6",
    "options": [{"value": "5", "label": "MP3 320"}, {"value": "6", "label": "FLAC CD"}],
}
# Declared as a plain string: its key name makes it write-only.
API_KEY = {"key": "apiKey", "label": "API key", "type": "string"}
TIME = re.compile(r'<time datetime="\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ" data-time="\w+">|</time>')


TIME_SCRIPT = f'<script src="{PATH}/static/times.js" defer></script>'
FIND_SCRIPT = f'<script src="{PATH}/static/settings_find.js" defer></script>'
DIAGNOSTICS_SCRIPT = f'<script src="{PATH}/static/diagnostics.js" defer></script>'
COPY_SCRIPT = f'<script src="{PATH}/static/copy.js" defer></script>'


def shown(page: str) -> str:
    """The page's text with its times as the server writes them (without their elements)."""
    return TIME.sub("", page)


@pytest.fixture(scope="module")
def world(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[DeliveryWorld]:
    nd = navidrome_factory()
    nd.create_user(LISTENER, LISTENER_PASSWORD)
    # A second admin (Navidrome gives admins every library, so none are set).
    nd.native(
        "POST",
        "user",
        json={"userName": HELPER, "name": HELPER, "password": HELPER_PASSWORD, "isAdmin": True},
    )
    replay = Replay()
    tmp = tmp_path_factory.mktemp("dash")
    # The configuration names the catalog and where its token is (the adapter's settings).
    (tmp / "token").write_text("configured-token")
    settings = {"kind": "sample", "token_file": tmp / "token"}
    with delivery_world(nd, tmp, catalog=replay.catalog(), catalog_settings=settings) as w:
        # Tests sign in often; the limit itself has a unit test (as Navidrome's is raised).
        w.app.dashboard.attempts.limit = 10_000
        yield w


@pytest.fixture
def browser(world: DeliveryWorld) -> Iterator[Browser]:
    b = Browser(world.server.base_url)
    yield b
    b.close()


@pytest.fixture
def admin(browser: Browser) -> Browser:
    signed = browser.sign_in(ADMIN_USER, ADMIN_PASSWORD)
    assert signed.status_code == 303, signed.text
    return browser


def saved_rows(world: DeliveryWorld, section: str) -> dict[str, str]:
    async def read() -> dict[str, str]:
        rows = await world.services.store.fetchall(
            "SELECT key, value FROM saved_settings WHERE section = ?", [section]
        )
        return {row["key"]: row["value"] for row in rows}

    return world.server.call(read)


def row_of(html: str, field_id: str) -> str:
    """The setting row holding the field ``field_id``."""
    rows = re.split(r'(?=<div class="setting[ "])', html)
    found = [row for row in rows if f'id="{field_id}"' in row]
    assert found, field_id
    return found[0]


def plan(
    *steps: list[int], seconds: float = 3.0, checks: bool = False, handover: float = 4.5
) -> dict[str, Any]:
    """A plan as addon_plan.js sends it: each step's add-ons, all with the same time."""
    return {
        "steps": [{"seconds": seconds, "addons": ids} for ids in steps],
        "checks": checks,
        "handover": handover,
    }


def post_plan(browser: Browser, sent: dict[str, Any] | str) -> httpx.Response:
    """POST /addons/plan as the page's script does: JSON in, JSON out."""
    text = sent if isinstance(sent, str) else json.dumps(sent)
    return browser.post(
        "addons/plan",
        {"plan": text, "csrf": browser.csrf()},
        headers={"accept": "application/json"},
    )


def plan_of(page: str) -> dict[str, Any]:
    """The plan the Add-ons page hands addon_plan.js."""
    found = re.search(r'<section class="group" id="plan"[^>]*data-plan="([^"]*)"', page)
    assert found, "no plan on the page"
    data: dict[str, Any] = json.loads(html.unescape(found.group(1)))
    return data


def steps_of(page: str) -> list[list[str]]:
    """The names of each step's add-ons, in the plan's order."""
    return [[addon["name"] for addon in step["addons"]] for step in plan_of(page)["steps"]]


class _Folds(HTMLParser):
    """A page's field ids and names, under an "Advanced settings" and outside it, and those
    one level deeper, under its "Rarely changed"; and whether each of them is open."""

    def __init__(self) -> None:
        super().__init__()
        self.inside: set[str] = set()
        self.outside: set[str] = set()
        self.rare: set[str] = set()
        self.open: list[bool] = []
        self.rare_open: list[bool] = []
        self._details: list[str] = []  # per <details> around: "more", "rare" or ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: v or "" for k, v in attrs}
        if tag == "details":
            classes = a.get("class", "").split()
            # (The Add-ons page's test song is folded in the same bar, but is no settings.)
            kind = "more" if "more-settings" in classes and "test-fold" not in classes else ""
            kind = "rare" if "more-rare" in classes else kind
            (self.rare_open if kind == "rare" else self.open if kind else []).append("open" in a)
            self._details.append(kind)
        found = {a[k] for k in ("id", "name") if a.get(k)}
        (self.inside if any(self._details) else self.outside).update(found)
        if "rare" in self._details:
            self.rare.update(found)

    def handle_endtag(self, tag: str) -> None:
        if tag == "details":
            self._details.pop()


def folds(page: str) -> _Folds:
    parser = _Folds()
    parser.feed(page)
    return parser


def units_said_twice(page: str) -> list[str]:
    """Setting labels whose unit for screen readers only repeats words of the label."""
    labels = re.findall(
        r'<label class="setting-label"[^>]*>([^<]*)'
        r'<span class="visually-hidden"> \(([^)]*)\)</span></label>',
        page,
    )
    return [
        f"{label} ({unit})"
        for label, unit in labels
        if set(re.findall(r"\w+", html.unescape(unit).lower()))
        <= set(re.findall(r"\w+", html.unescape(label).lower()))
    ]


# --- sign-in and admin rights ----------------------------------------------------------


def test_pages_need_a_signed_in_admin(browser: Browser, world: DeliveryWorld) -> None:
    for page in PAGES:
        response = browser.get(page)
        assert response.status_code == 303
        assert response.headers["location"] == f"{PATH}/sign-in?next={PATH}/{page}"
    before = world.services.deliverer.settings.cooldown_seconds
    posted = browser.post("playback", {"cooldown_seconds": "1", "csrf": "x"})
    assert posted.status_code == 303 and "sign-in" in posted.headers["location"]
    assert world.services.deliverer.settings.cooldown_seconds == before
    assert browser.get("static/shijhon.css").headers["content-type"].startswith("text/css")
    assert browser.get("static/fonts/OFL.txt").status_code == 200
    page = browser.get("sign-in")
    assert page.status_code == 200 and 'data-accent="' in page.text
    assert "Use your Navidrome account" in page.text


def test_personal_users_sign_in_and_wrong_passwords_are_refused(browser: Browser) -> None:
    accepted = browser.sign_in(LISTENER, LISTENER_PASSWORD)
    assert accepted.status_code == 303
    assert accepted.headers["location"] == f"{PATH}/collection"
    assert browser.get("addons").status_code == 403
    assert browser.get("playlists").status_code == 200
    assert browser.post("sign-out", {"csrf": browser.csrf()}).status_code == 303
    wrong = browser.sign_in(ADMIN_USER, "not-the-password")
    assert wrong.status_code == 400 and "Wrong username or password" in wrong.text
    assert 'value="admin"' in wrong.text
    assert browser.get("addons").status_code == 303


def test_refresh_reauthentication_explains_preserved_library_choices(browser: Browser) -> None:
    notice = "Sign in again to continue. Your settings and library choices are kept."
    ordinary = browser.get("sign-in")
    assert ordinary.status_code == 200 and notice not in ordinary.text
    changed_access = browser.get("sign-in?reason=access")
    assert changed_access.status_code == 200 and notice not in changed_access.text
    assert "Signed out: your account or library access changed in Navidrome." in changed_access.text
    assert 'class="notice notice-error" role="alert"' in changed_access.text

    assert browser.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
    assert browser.get("sign-in").status_code == 303
    refresh = browser.get(f"sign-in?reauth=1&next={PATH}/collection")
    assert refresh.status_code == 200
    assert f'<div class="notice" role="status"><p>{notice}</p></div>' in refresh.text
    assert 'class="notice notice-error"' not in refresh.text
    values = forms(refresh.text)[f"{PATH}/sign-in"]
    values.update(username=ADMIN_USER, password="wrong-password")
    wrong = browser.post("sign-in", values)
    assert wrong.status_code == 400 and "Wrong username or password" in wrong.text
    assert f'value="{PATH}/collection"' in wrong.text
    values = forms(wrong.text)[f"{PATH}/sign-in"]
    values.update(username=ADMIN_USER, password=ADMIN_PASSWORD)
    accepted = browser.post("sign-in", values)
    assert accepted.status_code == 303 and accepted.headers["location"] == f"{PATH}/collection"
    assert forms(refresh.text)[f"{PATH}/sign-in"]["next"] == f"{PATH}/collection"
    assert browser.get("addons").status_code == 200


def test_sign_in_needs_its_own_form(browser: Browser) -> None:
    """A sign-in posted from elsewhere (no sign-in cookie and token) is refused."""
    response = browser.post(
        "sign-in", {"signin": "made-up", "username": ADMIN_USER, "password": ADMIN_PASSWORD}
    )
    assert response.status_code == 400 and "shijhon_session" not in str(response.headers)
    assert browser.get("addons").status_code == 303


def test_demoted_admin_keeps_personal_access_only(world: DeliveryWorld, browser: Browser) -> None:
    assert browser.sign_in(HELPER, HELPER_PASSWORD).status_code == 303
    assert browser.get("addons").status_code == 200
    users = {u["userName"]: u for u in world.nd.native("GET", "user").json()}
    helper = users[HELPER]
    world.nd.native("PUT", f"user/{helper['id']}", json={**helper, "isAdmin": False})
    try:
        response = browser.get("addons")
        assert response.status_code == 403
        assert browser.get("playlists").status_code == 200
        assert browser.get("addons").status_code == 403
    finally:
        world.nd.native("PUT", f"user/{helper['id']}", json={**helper, "isAdmin": True})


def test_signing_out_ends_the_session(admin: Browser) -> None:
    assert admin.get("addons").status_code == 200
    out = admin.post("sign-out", {"csrf": admin.csrf()})
    assert out.status_code == 303 and out.headers["location"] == f"{PATH}/sign-in"
    assert admin.get("addons").status_code == 303


def test_forms_need_the_session_token(world: DeliveryWorld, admin: Browser) -> None:
    before = saved_rows(world, "appearance")
    assert admin.post("appearance", {"accent": "purple", "csrf": "forged"}).status_code == 403
    assert admin.post("appearance", {"accent": "purple"}).status_code == 403
    cross = admin.post(
        "appearance",
        {"accent": "purple", "csrf": admin.csrf()},
        headers={"sec-fetch-site": "cross-site"},
    )
    assert cross.status_code == 403
    assert saved_rows(world, "appearance") == before


# --- the pages --------------------------------------------------------------------------


def test_every_page_names_its_author_its_license_and_its_source(
    world: DeliveryWorld, admin: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The footer of every page, the sign-in page and the page of an admin whose rights
    cannot be checked too: the version, the author, the license and a link to the
    source - the address Shijhon names itself to add-ons by, the one place that holds it."""
    legal = (
        f'<p class="legal">Shijhon <code>{__version__}</code> \u00b7 \u00a9 2026 Jasshl \u00b7'
        f' AGPL-3.0-or-later \u00b7 <a href="{PROJECT_URL}" rel="noreferrer">Source</a></p>'
    )
    assert PROJECT_URL == "https://github.com/Jasshl/shijhon" and PROJECT_URL in USER_AGENT
    assert importlib.metadata.version("shijhon") == __version__ == "0.11.0"
    for page in PAGES:
        assert admin.get(page).text.count(legal) == 1, page

    async def unknown(self: AccessService, username: str, *, expected_user_id: str) -> None:
        raise AccessUnavailable

    monkeypatch.setattr(AccessService, "personal", unknown)
    unverified = admin.get("addons")
    assert unverified.status_code == 503 and unverified.text.count(legal) == 1
    monkeypatch.undo()
    stranger = Browser(world.server.base_url)
    try:
        assert stranger.get("sign-in").text.count(legal) == 1
        wrong = stranger.sign_in(ADMIN_USER, "not-the-password")
        assert wrong.status_code != 303 and wrong.text.count(legal) == 1
    finally:
        stranger.close()


def test_every_page_renders(admin: Browser) -> None:
    assert admin.get("").headers["location"] == f"{PATH}/addons"
    for page, heading in PAGES.items():
        response = admin.get(page)
        assert response.status_code == 200, (page, response.text)
        html = response.text
        assert f"<h1>{heading}</h1>" in html
        assert f"<title>{heading} \u2013 Shijhon</title>" in html
        assert re.search(r'<html lang="en" data-accent="[a-z]+">', html)
        if page != "appearance":
            assert f'<a href="{PATH}/{page}" aria-current="page">' in html
        else:
            assert f'href="{PATH}/appearance" aria-current="page">' in html
        assert f'href="{PATH}/static/shijhon.css"' in html
        assert '<span class="visually-hidden">Signed in as </span>admin</span>' in html
        assert response.headers["cache-control"] == "no-store"
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
        # (The scripts: times in the browser's zone, the server's without it; and on the
        # Server pages the sidebar's settings search, whose field opens a page of results
        # without it.)
        assert f'action="{PATH}/settings/find"' in html
        assert (FIND_SCRIPT in html) == (page in SERVER_PAGES), page
        # (Diagnostics has its Copy report button's, and the Add-ons page's first steps the
        # Copy button's beside the demo add-on's address.)
        scripts = (
            (TIME_SCRIPT, FIND_SCRIPT)
            + ((DIAGNOSTICS_SCRIPT,) if page == "diagnostics" else ())
            + ((COPY_SCRIPT,) if page == "addons" else ())
        )
        assert "<script" not in functools.reduce(lambda text, s: text.replace(s, ""), scripts, html)
        assert "built-in method" not in html and "bound method" not in html  # no Python objects
        # Every form that changes something carries the session's token.
        for action, fields in forms(html).items():
            if action == f"{PATH}/settings/find":  # (a search: it changes nothing)
                continue
            assert fields.get("csrf"), (page, action)
        assert not units_said_twice(html), page
    library = admin.get("library").text  # this world completes no albums (fill is off)
    assert "Albums are not completed now: they show only your songs." in library
    assert 'id="look"' not in library and 'id="completed"' not in library
    assert 'name="enabled"' in library and 'name="refresh_track_lists"' in library
    assert 'name="auto_min_songs"' not in library and 'name="library_pass"' not in library


def test_the_playback_page_is_generated_from_the_settings(admin: Browser) -> None:
    html = admin.get("playback").text
    from shijhon.config import DeliverySettings

    cleanup = admin.get("cleanup").text
    for key in DeliverySettings.model_fields:
        if key in ("keep_streamed_audio", "delivered_days", "delivered_gb"):  # on Cleanup
            assert f'name="{key}"' not in html and f'name="{key}"' in cleanup, key
        elif key in ("ready_checks", "ready_handover_seconds"):  # the plan's, on Add-ons
            row_id = "delivery-" + key.replace("_", "-")
            assert f'name="{key}"' not in html and f'id="{row_id}"' not in html, key
        else:
            assert f'name="{key}"' in html, key
    # The routing modes and their roles are gone: the plan on Add-ons decides.
    for gone in ("routing", "primary_source", "reliable_source", "max_attempts"):
        assert f'name="{gone}"' not in html, gone
    assert "Songs from add-ons" in html and "Primary first" not in html
    budget = row_of(html, "delivery-budget-seconds")
    # The harness configures 2.5 s: the configuration's value is the default here.
    assert 'value="2.5"' in budget and "Default 2.5 s, from the configuration" in budget
    assert 'inputmode="decimal"' in budget and 'type="text"' in budget
    assert 'type="number"' not in html
    # Two settings of one thing share a row: the errors and the timeouts before a cooldown.
    cooldown = row_of(html, "delivery-cooldown-timeouts")
    assert 'id="delivery-cooldown-errors"' in cooldown and 'inputmode="numeric"' in cooldown
    assert ">Failures before cooldown</label>" in cooldown
    assert "Default 3 errors or 2 timeouts" in cooldown
    assert (
        '<label class="visually-hidden" for="delivery-cooldown-timeouts">'
        "Timeouts before cooldown</label>" in cooldown
    )
    length = row_of(html, "delivery-length-tolerance-percent")
    assert 'id="delivery-length-tolerance-seconds"' in length and ">or</span>" in length
    start = row_of(html, "delivery-dash-start")
    assert '<option value="complete">When joined</option>' in start
    assert "tag-restart" not in row_of(html, "delivery-ahead-window-seconds")  # live
    # A screen reader hears a unit the label does not say already, and only then.
    assert (
        '>Default step and download time<span class="visually-hidden"> (seconds)</span></label>'
        in html
    )
    rate = row_of(html, "delivery-addon-requests-per-second")
    assert ">Requests a second</label>" in rate and 'class="unit" aria-hidden="true">/s<' in rate


def test_the_settings_most_people_change_come_first(world: DeliveryWorld, admin: Browser) -> None:
    """Each settings page starts with the settings most people change; the others are
    under one collapsed "More settings" (their group's ``more``), and none is left out. It
    opens for a row that has to be seen: a failed save's, or one saved just now."""
    from shijhon.dashboard import sections
    from shijhon.dashboard.core import DOWNLOAD_LIMITS, PLAN_SETTINGS
    from shijhon.dashboard.fields import GROUPS

    on_cleanup = folds(admin.get("cleanup").text)
    pages = {"playback": "delivery", "catalog": "catalog", "library": "fill"}
    for page, section in {**pages, "cleanup": "cleanup"}.items():
        found = folds(admin.get(page).text)
        assert found.open == ([False] if page in pages else []), page  # one, collapsed
        assert found.rare_open == ([False] if page in pages else []), page  # and one inside
        groups = {group.key: group for group in GROUPS[section]}
        for f in sections.fields_of(section, "sample" if section == "catalog" else "none"):
            here = {f.id, f.key}
            if page == "playback" and f.key in DOWNLOAD_LIMITS:  # downloaded audio: Cleanup
                assert here & on_cleanup.outside and not here & found.outside, f.key
                continue
            if page == "playback" and f.key in PLAN_SETTINGS:  # the plan's: Add-ons
                assert not here & (found.outside | found.inside), f.key
                continue
            group = groups.get(f.meta.group, GROUPS[section][-1])
            more = group.more
            shown, hidden = (found.inside, found.outside) if more else (found.outside, found.inside)
            assert here & shown and not here & hidden, (page, f.key, more)
            assert bool(here & found.rare) == group.rare, (page, f.key, group.rare)
    assert "search-budget-seconds" in folds(admin.get("catalog").text).inside  # the wait
    # An add-on's settings: its own first, then where it runs and its address; its time and
    # limits under its "More settings".
    world.clear_sources()
    try:
        source = world.add_source(world.addon("Folded", settings=[QUALITY]))
        page = admin.get("addons").text
        found, prefix = folds(page), f"addon-{source}"
        shown = {f"{prefix}-s-quality", f"{prefix}-reach", f"{prefix}-manifest"}
        assert shown <= found.outside and found.open == [False]
        assert page.index(f'id="{prefix}-s-quality"') < page.index(f'id="{prefix}-reach"')
        limits = ("budget", "requests-per-second", "request-burst", "audio-openings")
        assert {f"{prefix}-{name}" for name in limits} <= found.inside
        # Open once after a change of its time or limits, not of the settings shown first.
        action = f"addons/{source}/settings"
        assert admin.submit("addons", {"budget_seconds": "3"}, action).status_code == 303
        page = admin.get("addons").text
        assert folds(page).open == [True] and ">1 changed</span>" in page
        assert folds(admin.get("addons").text).open == [False]
        assert admin.submit("addons", {"setting.quality": "5"}, action).status_code == 303
        assert folds(admin.get("addons").text).open == [False]
    finally:
        world.clear_sources()
    # Open for a failed save of one of its settings, not of one shown first.
    assert folds(admin.submit("playback", {"seek_timeout_seconds": "abc"}).text).open == [True]
    assert folds(admin.submit("playback", {"budget_seconds": "abc"}).text).open == [False]
    try:  # and for one saved just now, once; it says how many are not at their default
        assert admin.submit("playback", {"warm_ahead_depth": "3"}).status_code == 303
        saved = admin.get("playback").text
        assert folds(saved).open == [True] and ">1 changed</span>" in saved
        again = admin.get("playback").text
        assert folds(again).open == [False] and ">1 changed</span>" in again
    finally:
        assert admin.submit("playback", {"warm_ahead_depth": "2"}).status_code == 303
    assert 'class="more-changed"' not in admin.get("playback").text


def test_rarely_changed_settings_open_when_they_need_to_be_seen(admin: Browser) -> None:
    """ "Rarely changed" inside "Advanced settings" opens, with it, for a failed save of one
    of its rows and for a search result that leads to one; a row under "Advanced settings"
    alone opens that one only."""
    assert (lambda f: (f.open, f.rare_open))(
        folds(admin.submit("playback", {"pin_ttl_seconds": "abc"}).text)
    ) == ([True], [True])
    assert (lambda f: (f.open, f.rare_open))(
        folds(admin.submit("playback", {"seek_timeout_seconds": "abc"}).text)
    ) == ([True], [False])
    for page, show, levels in (
        ("playback", "delivery-pin-ttl-seconds", ([True], [True])),
        ("playback", "delivery-cooldown-timeouts", ([True], [False])),  # a pair's second
        ("playback", "delivery-budget-seconds", ([False], [False])),  # shown first
        ("playback", "nothing-here", ([False], [False])),
        ("library", "fill-pass-start-seconds", ([True], [True])),
        ("catalog", "search-budget-seconds", ([True], [False])),  # the wait: its own form
    ):
        found = folds(admin.get(f"{page}?show={show}").text)
        assert (found.open, found.rare_open) == levels, (page, show)


def test_a_setting_is_found_by_its_words(world: DeliveryWorld, admin: Browser) -> None:
    """The sidebar's field finds a setting by its label, its key or its description: as a
    page of results without JavaScript, and as one list for the browser's script. A result
    links to its page, opening the folds it is in."""
    page = admin.get("settings/find?q=cooldown")
    assert page.status_code == 200 and "<h1>Find a setting</h1>" in page.text
    results = re.findall(r'<li><a href="([^"]+)">([^<]+)</a>', page.text)
    assert results[0] == (
        f"{PATH}/playback?show=delivery-cooldown-seconds#delivery-cooldown-seconds",
        "Cooldown",
    )
    assert "Playback \u203a Advanced settings \u203a Add-ons that fail" in page.text
    # By key; the second of a row's two settings links to its own control.
    key = admin.get("settings/find?q=length_tolerance_percent").text
    assert f"{PATH}/playback?show=delivery-length-tolerance-percent#" in key
    # By a word of the description only, and across pages; a page shown first: no "show".
    words = admin.get("settings/find?q=placeholder").text
    assert f'href="{PATH}/cleanup#delivery-delivered-days"' in words
    assert "Rarely changed" in admin.get("settings/find?q=link reuse").text
    assert f'href="{PATH}/addons#plan"' in admin.get("settings/find?q=ready add-on").text
    none = admin.get("settings/find?q=zzzz nothing").text
    assert "No setting matches" in none and "<ol" not in none
    # The browser's list: asked once, then unchanged.
    listed = admin.get("settings/find.json")
    assert listed.status_code == 200 and listed.headers["content-type"] == "application/json"
    items = listed.json()
    keys = {item["k"] for item in items}
    assert {"delivery.cooldown_seconds", "search.budget_seconds", "notifications.urls"} <= keys
    assert "delivery.ready_checks" in keys and "search.min_query_length" not in keys  # file only
    assert "playlists.allow_private_api" not in keys
    again = admin.get("settings/find.json", headers={"if-none-match": listed.headers["etag"]})
    assert again.status_code == 304
    # Only for administrators.
    stranger = Browser(world.server.base_url)
    try:
        assert stranger.get("settings/find?q=cooldown").status_code in (303, 401, 403)
    finally:
        stranger.close()


def test_number_fields_take_a_comma_or_a_dot(world: DeliveryWorld, admin: Browser) -> None:
    settings = world.services.deliverer.settings
    try:
        saved = admin.submit("playback", {"seek_timeout_seconds": "1,5"})
        assert saved.status_code == 303
        assert settings.seek_timeout_seconds == 1.5
        page = admin.get("playback").text
        row = row_of(page, "delivery-seek-timeout-seconds")
        assert 'value="1.5"' in row and "tag-saved" in row and "is-modified" in row
        assert "Saved 1 change at" in page
        assert admin.submit("playback", {"seek_timeout_seconds": " 1.25 "}).status_code == 303
        assert settings.seek_timeout_seconds == 1.25
        assert admin.submit("playback", {"warm_ahead_depth": "3"}).status_code == 303
        assert settings.warm_ahead_depth == 3
        assert admin.submit("playback", {"warm_ahead_depth": "3,5"}).status_code == 400
        assert settings.warm_ahead_depth == 3
    finally:
        admin.submit("playback", {"seek_timeout_seconds": "3", "warm_ahead_depth": "2"})
    assert "seek_timeout_seconds" not in saved_rows(world, "delivery")  # the default again


def test_invalid_values_save_nothing_and_say_why(world: DeliveryWorld, admin: Browser) -> None:
    settings = world.services.deliverer.settings
    before = (settings.seek_timeout_seconds, settings.max_wait_seconds)
    bad = admin.submit("playback", {"seek_timeout_seconds": "abc", "cooldown_seconds": "5"})
    assert bad.status_code == 400
    assert "Nothing saved: 1 setting needs a different value" in bad.text
    row = row_of(bad.text, "delivery-seek-timeout-seconds")
    assert "is-invalid" in row and 'value="abc"' in row and 'aria-invalid="true"' in row
    assert "Enter a number, e.g. 4.5." in row
    assert 'href="#delivery-seek-timeout-seconds"' in bad.text
    assert "Not saved" in bad.text
    across = admin.submit("playback", {"max_wait_seconds": "2"})  # below the 2.5 s budget
    assert across.status_code == 400
    wait = row_of(across.text, "delivery-max-wait-seconds")
    assert "Must be at least the time for a new step (2.5 s)" in wait
    assert "is below the time for a new step." in across.text
    low = admin.submit("playback", {"cooldown_timeouts": "0"})
    assert "Enter a whole number of at least 1." in low.text
    assert (settings.seek_timeout_seconds, settings.max_wait_seconds) == before
    assert settings.cooldown_seconds == 1.5  # the valid change in the failed form: not saved


def test_a_new_plan_takes_effect_at_once(world: DeliveryWorld, admin: Browser) -> None:
    """The plan saved on the Add-ons page decides the next song's add-on, without a restart."""
    world.clear_sources()
    first, second = world.addon("RouteFirst"), world.addon("RouteSecond")
    one, two = world.add_source(first), world.add_source(second)
    song, _, audio = world.placeholder_track("dash-route", [first, second])
    try:
        assert world.client().request("stream", {"id": song}).content == world.final_form(
            song, audio
        )
        assert first.requests("audio") and not second.requests("audio")
        saved = post_plan(admin, plan([two], [one]))
        assert saved.status_code == 200 and saved.json() == {"saved": True}
        world.services.deliverer.forget(song)
        first.clear()
        assert world.client().request("stream", {"id": song}).content == world.final_form(
            song, audio
        )
        assert second.requests("audio") and not first.requests("audio")
    finally:
        world.clear_sources()


def test_the_limits_per_addon_take_effect_at_once(world: DeliveryWorld, admin: Browser) -> None:
    """What one add-on is sent in all - set on the Playback page for every add-on
    without limits of its own, from the next request on."""
    world.clear_sources()
    addon = world.addon("Paced")
    world.add_source(addon)
    sources = world.services.sources
    (source,) = world.server.call(sources.enabled)
    before = sources.paces.defaults
    assert source.pace is not None and source.pace.limits == before
    page = admin.get("playback").text
    assert "Limits per add-on" in page
    for row in ("addon-requests-per-second", "addon-request-burst", "addon-audio-openings"):
        assert "tag-restart" not in row_of(page, f"delivery-{row}"), row
    try:
        saved = admin.submit(
            "playback",
            {
                "addon_requests_per_second": "1,5",
                "addon_request_burst": "3",
                "addon_audio_openings": "2",
            },
        )
        assert saved.status_code == 303
        assert sources.paces.defaults == Limits(1.5, 3, 2)
        assert source.pace.limits == Limits(1.5, 3, 2)  # the add-on's count goes on with them
        assert admin.submit("playback", {"addon_request_burst": "0"}).status_code == 400
        assert admin.submit("playback", {"addon_requests_per_second": "-2"}).status_code == 400
        assert source.pace.limits == Limits(1.5, 3, 2)
    finally:
        back = {
            "addon_requests_per_second": str(before.requests_per_second),
            "addon_request_burst": str(before.request_burst),
            "addon_audio_openings": str(before.audio_openings),
        }
        assert admin.submit("playback", back).status_code == 303
        world.clear_sources()
    assert source.pace.limits == before


def test_a_rate_limited_manifest_check_leaves_the_addon_alone(
    world: DeliveryWorld, admin: Browser
) -> None:
    """The dashboard's own requests honor "too many requests" like every other - the
    add-on is left alone for the time it names, by playback too - and are not sent while
    it is."""
    world.clear_sources()
    addon = world.addon("Busy")
    source = world.add_source(addon)
    sources = world.services.sources
    try:
        addon.manifest_status, addon.retry_after = 429, "40"
        page = admin.get("addons").text
        assert "Manifest unreachable:" in page and "HTTP 429" in page
        assert len(addon.requests("manifest")) == 1
        world.server.call(sources.enabled)
        until = sources.cooling_until(source)
        assert until is not None and 30 < until - time.time() <= 40.5
        # While it is left alone the page asks nothing (what it read before stands).
        addon.manifest_status = None
        world.app.dashboard.checks.every = 0
        assert "HTTP 429" in admin.get("addons").text
        assert len(addon.requests("manifest")) == 1
        # An answer that names no time: the configured cooldown, as for playback.
        quiet = world.addon("Quiet")
        other = world.add_source(quiet)
        quiet.manifest_status, quiet.retry_after = 429, None
        admin.get("addons")
        world.server.call(sources.enabled)
        until = sources.cooling_until(other)
        cooldown = world.services.deliverer.settings.cooldown_seconds
        assert until is not None and 0 < until - time.time() <= cooldown + 0.1
    finally:
        world.app.dashboard.checks.every = 60.0
        world.clear_sources()


def test_the_download_burst_and_the_jobs_at_once_take_effect_at_once(
    world: DeliveryWorld, admin: Browser
) -> None:
    """With an hourly quota, the burst applies live; warm-ahead jobs and DASH joins do too."""
    limits = world.services.download_first.limits
    warm = world.services.interceptor.warm
    dash = world.services.deliverer.dash
    assert limits is not None and warm is not None and dash is not None
    before = (limits.burst, warm.jobs, dash.joins_at_once)
    before_hour = limits.per_hour
    assert (warm.jobs, dash.joins_at_once) == (2, 3)  # the built-in defaults
    page = admin.get("playback").text
    assert "tag-restart" not in row_of(page, "delivery-user-download-burst")
    assert "tag-restart" not in row_of(page, "delivery-warm-ahead-jobs")
    assert "tag-restart" not in row_of(page, "delivery-dash-joins-at-once")
    try:
        saved = admin.submit(
            "playback",
            {
                "user_downloads_per_hour": "120",
                "user_download_burst": "6",
                "warm_ahead_jobs": "1",
                "dash_joins_at_once": "1",
            },
        )
        assert saved.status_code == 303
        assert (limits.burst, warm.jobs, dash.joins_at_once) == (6, 1, 1) and limits.most == 6
        assert admin.submit("playback", {"warm_ahead_jobs": "0"}).status_code == 400
        assert admin.submit("playback", {"dash_joins_at_once": "0"}).status_code == 400
        assert (warm.jobs, dash.joins_at_once) == (1, 1)
        assert admin.submit("playback", {"user_downloads_per_hour": "0"}).status_code == 303
        assert limits.per_hour == 0 and limits.burst == 6 and limits.most == 0
    finally:
        back = {
            "user_downloads_per_hour": str(before_hour),
            "user_download_burst": str(before[0]),
            "warm_ahead_jobs": str(before[1]),
            "dash_joins_at_once": str(before[2]),
        }
        assert admin.submit("playback", back).status_code == 303
    assert (limits.burst, warm.jobs, dash.joins_at_once) == before
    assert limits.per_hour == before_hour


def test_restart_only_settings_say_so(world: DeliveryWorld, admin: Browser) -> None:
    page = admin.get("catalog").text
    assert "tag-restart" in row_of(page, "catalog-region")
    assert "tag-restart" not in row_of(page, "catalog-artwork-size")
    try:
        assert admin.submit("catalog", {"region": "GB"}).status_code == 303
        assert saved_rows(world, "catalog")["region"] == '"gb"'
        page = admin.get("addons").text
        assert "<strong>Restart needed.</strong> 1 saved setting applies after Shijhon" in page
        assert "restarts: Region (Catalog)." in page
        assert "Region, saved" in admin.get("diagnostics").text
        assert admin.submit("catalog", {"artwork_size": "600"}).status_code == 303
        assert world.services.commits is not None
        assert world.services.commits.artwork_size == 600  # live
    finally:
        admin.submit("catalog", {"region": "xx", "artwork_size": "1200"})
    assert saved_rows(world, "catalog") == {}
    assert "Restart needed" not in admin.get("addons").text


def test_the_daily_cap_on_adding_is_set_on_the_catalog_page_and_applies_at_once(
    world: DeliveryWorld, admin: Browser
) -> None:
    """An administrator sets how many releases an account may add in a day on the Catalog
    page, among the settings shown first; no limit by default, applied without a restart,
    and a value that is no count is refused."""
    cap = world.services.daily_cap
    assert cap is not None and cap.limit == 0  # the default: nothing is limited
    page = admin.get("catalog").text
    row = row_of(page, "catalog-user-releases-per-day")
    assert "Releases a user may add each day" in row and "tag-restart" not in row
    assert "0: no limit." in row and 'value="0"' in row
    assert "catalog-user-releases-per-day" in folds(page).outside  # not under Advanced
    try:
        assert admin.submit("catalog", {"user_releases_per_day": "25"}).status_code == 303
        assert saved_rows(world, "catalog")["user_releases_per_day"] == "25"
        assert cap.limit == 25  # live
        assert "Restart needed" not in admin.get("addons").text
        refused = admin.submit("catalog", {"user_releases_per_day": "-1"})
        assert refused.status_code == 400 and cap.limit == 25
        refused = admin.submit("catalog", {"user_releases_per_day": "many"})
        assert refused.status_code == 400 and cap.limit == 25
    finally:
        assert admin.submit("catalog", {"user_releases_per_day": "0"}).status_code == 303
    assert cap.limit == 0 and saved_rows(world, "catalog") == {}


def test_the_catalog_page_checks_and_keeps_its_token_secret(
    world: DeliveryWorld, admin: Browser
) -> None:
    page = admin.get("catalog").text
    assert "Answering, checked" in page
    assert admin.post("catalog/check", {"csrf": admin.csrf()}).status_code == 303
    token_row = row_of(page, "catalog-token")
    assert 'type="password"' in token_row and 'autocomplete="new-password"' in token_row
    assert "Not set" in token_row
    assert "Catalog not connected" not in page
    missing = admin.submit("catalog", {"kind": "sample", "token_file": ""})
    assert missing.status_code == 400
    assert "Set a token, a token file or a token service" in missing.text
    unreadable = admin.submit("catalog", {"kind": "sample", "token_file": "/nonexistent/x"})
    assert "can't read a token from this file" in html.unescape(unreadable.text)
    assert saved_rows(world, "catalog") == {}  # nothing of a refused save is kept
    # Another catalog cannot be chosen unless it is installed.
    unknown = admin.submit("catalog", {"kind": "elsewhere"})
    assert unknown.status_code == 400 and "Choose one of the listed values" in unknown.text


def test_choosing_another_catalog_shows_its_settings_and_what_it_says(
    world: DeliveryWorld, admin: Browser
) -> None:
    """The Catalog page's settings are the chosen adapter's: its form says whose
    settings it holds, another catalog's page has none of them, and an adapter's notice
    (the demo: its data is invented) is on the page."""
    page = admin.get("catalog").text
    assert 'name="shown-kind" value="sample"' in page
    assert "Sample catalog, region <code>xx</code>" in admin.get("diagnostics").text
    assert ">Demo (invented data) (legacy)</option>" in page and "are invented" not in page
    try:
        assert admin.submit("catalog", {"kind": "demo"}).status_code == 303
        assert saved_rows(world, "catalog") == {"kind": '"demo"'}
        page = admin.get("catalog").text
        assert 'name="shown-kind" value="demo"' in page
        assert 'id="catalog-token"' not in page and 'id="catalog-region"' not in page
        assert "its artists, albums and songs are invented" in page
        assert "restarts: Catalog (Catalog)." in admin.get("addons").text
        # The sample catalog's token typed into the demo's page is not saved as anything.
        admin.submit("catalog", {"token": SECRET_TOKEN})
        assert saved_rows(world, "catalog") == {"kind": '"demo"'}
    finally:
        assert admin.submit("catalog", {"kind": "sample"}).status_code == 303
    assert saved_rows(world, "catalog") == {}
    assert 'id="catalog-token"' in admin.get("catalog").text


def test_the_catalog_is_one_choice_saved_once(world: DeliveryWorld, admin: Browser) -> None:
    """The Catalog page's one select lists None, each add-on that supplies a catalog and
    the installed adapters as legacy; choosing an add-on is one save, which stores the kind
    with the add-on. An add-on without a catalog is neither listed nor accepted."""
    world.clear_sources()
    world.add_source(world.addon("Holder", catalog=FakeCatalog()))
    world.add_source(world.addon("Plain"))
    page = html.unescape(admin.get("catalog").text)
    choice = row_of(page, "catalog-kind")
    assert '<option value="addon:Holder">Holder</option>' in choice
    assert "Plain" not in choice and "An add-on's catalog" not in choice
    assert ">Sample catalog (legacy)</option>" in choice
    assert 'id="catalog-addon"' not in page  # (the add-on is chosen in the one select)
    before = saved_rows(world, "catalog")
    try:
        plain = admin.submit("catalog", {"kind": "addon:Plain"})
        assert plain.status_code == 400 and "Not saved" in plain.text
        assert "Choose one of the listed add-ons." in row_of(plain.text, "catalog-kind")
        assert 'href="#catalog-kind"' in plain.text  # (the notice links to the choice)
        assert saved_rows(world, "catalog") == before == {}
        saved = admin.submit("catalog", {"kind": "addon:Holder"})
        assert saved.status_code == 303
        # (With the kind its settings are for, as every adapter's saved settings.)
        assert saved_rows(world, "catalog") == {
            "kind": '"addon"',
            "addon": '"Holder"',
            "(adapter)": '"addon"',
        }
        page = html.unescape(admin.get("catalog").text)
        assert '<option value="addon:Holder" selected>Holder</option>' in page
        waiting = html.unescape(admin.get("addons").text)
        assert "Restart needed" in waiting  # the catalog starts then
        # (One choice on the page, so one waiting setting: not also the add-on's row.)
        assert "1 saved setting applies after Shijhon restarts: Catalog (Catalog)." in waiting
        # An add-on chosen that no longer has a catalog stays chosen, and says why.
        world.clear_sources()
        world.add_source(world.addon("Holder"))
        choice = row_of(html.unescape(admin.get("catalog").text), "catalog-kind")
        assert '<option value="addon:Holder" selected>Holder (no catalog)</option>' in choice
    finally:
        assert admin.submit("catalog", {"kind": "sample"}).status_code == 303
    assert saved_rows(world, "catalog") == {}


def test_the_wait_for_the_catalog_is_set_on_the_catalog_page(
    world: DeliveryWorld, admin: Browser
) -> None:
    """How long a search or an artist page waits for the catalog (``[search]
    budget_seconds``): 8 seconds unless changed, a form of its own on the Catalog
    page, applied at once."""
    additions = world.services.additions
    assert additions is not None and additions.budget == 8.0
    page = admin.get("catalog").text
    row = row_of(page, "search-budget-seconds")
    assert "Wait for the catalog" in row and 'value="8"' in row and "Default 8 s" in row
    assert "goes out as soon as the catalog replies" in row and "Applies after restart" not in row
    try:
        for bad in ("0", "-1", "soon", "500"):
            refused = admin.submit("catalog", {"budget_seconds": bad}, "catalog/wait")
            assert refused.status_code == 400 and "Not saved" in refused.text, bad
        assert saved_rows(world, "search") == {} and additions.budget == 8.0
        saved = admin.submit("catalog", {"budget_seconds": "5,5"}, "catalog/wait")
        assert saved.status_code == 303
        assert saved_rows(world, "search") == {"budget_seconds": "5.5"}
        assert additions.budget == 5.5  # at once: nothing waits for a restart
        page = admin.get("catalog").text
        assert "Restart needed" not in page and 'value="5.5"' in page
        # The catalog's own form leaves it alone, and it leaves the catalog's settings.
        assert admin.submit("catalog", {"cache_seconds": "3600"}).status_code == 303
        assert saved_rows(world, "search") == {"budget_seconds": "5.5"}
    finally:
        back = admin.submit("catalog", {"budget_seconds": "8"}, "catalog/wait")
        assert back.status_code == 303
    assert saved_rows(world, "search") == {} and additions.budget == 8.0


def test_the_radio_s_refresh_and_varied_picks_are_set_on_the_catalog_page(
    world: DeliveryWorld, admin: Browser
) -> None:
    """With the wait for the catalog: how old a saved radio may get before it is made again
    (a day), and whether a few of its songs are picked at random from its top (on); both
    applied at once."""
    additions, radio = world.services.additions, world.services.radio
    assert additions is not None and additions.discographies is not None and radio is not None
    discographies = additions.discographies
    assert discographies.radio_max_age == 86400 and discographies.max_age == 7 * 86400
    page = admin.get("catalog").text
    assert "Searches, artist pages and radio" in page
    age = row_of(page, "search-radio-max-age-days")
    assert "Refresh radios after" in age and 'value="1"' in age and "Applies after" not in age
    varied = row_of(page, "search-radio-varied-picks")
    assert "Vary the songs of a radio" in varied and "checked" in varied
    was = radio.varied
    try:
        saved = admin.submit(
            "catalog",
            {"radio_max_age_days": "2", "radio_varied_picks": "false"},
            "catalog/wait",
        )
        assert saved.status_code == 303
        rows = saved_rows(world, "search")
        assert set(rows) == {"radio_max_age_days", "radio_varied_picks"}
        assert float(rows["radio_max_age_days"]) == 2 and rows["radio_varied_picks"] == "false"
        assert discographies.radio_max_age == 2 * 86400 and radio.varied is False
        assert discographies.max_age == 7 * 86400  # (discographies keep theirs)
    finally:
        back = admin.submit(
            "catalog", {"radio_max_age_days": "1", "radio_varied_picks": "true"}, "catalog/wait"
        )
        assert back.status_code == 303
        radio.varied = was
    assert saved_rows(world, "search") == {} and discographies.radio_max_age == 86400


# --- restart --------------------------------------------------------------------------------


@pytest.fixture
def restarts(world: DeliveryWorld) -> Iterator[list[str]]:
    """Shijhon as ``shijhon serve`` runs it where something starts it again: the restart
    is offered - here its last step only notes that it was asked for."""
    asked: list[str] = []
    world.app.restarter = lambda: asked.append("restart")
    try:
        yield asked
    finally:
        world.app.restarter = None
        world.app.restarting = False


def test_restart_is_one_press_for_a_signed_in_admin_only(
    world: DeliveryWorld, browser: Browser, restarts: list[str]
) -> None:
    """A POST with the session and its token, like every action: no GET, no form from
    elsewhere, nobody signed out."""
    assert browser.get("restart").status_code in (303, 405)  # no GET restarts anything
    signed_out = browser.post("restart", {"csrf": "x", "next": f"{PATH}/diagnostics"})
    assert signed_out.status_code == 303 and "/sign-in" in signed_out.headers["location"]
    assert browser.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
    assert browser.get("restart").status_code == 405
    assert browser.post("restart", {"csrf": "not-the-token"}).status_code == 403
    cross = browser.post(
        "restart", {"csrf": browser.csrf()}, headers={"sec-fetch-site": "cross-site"}
    )
    assert cross.status_code == 403
    time.sleep(0.7)
    assert restarts == [] and not world.app.restarting

    page = browser.get("diagnostics").text
    assert ">Restart Shijhon</button>" in page and "docker compose restart" not in page
    assert "Songs that are playing may stop" in page
    pressed = browser.submit("diagnostics", {}, "restart")
    assert pressed.status_code == 303
    where = pressed.headers["location"]
    assert where.startswith(f"{PATH}/restarting?boot=") and where.endswith("diagnostics")
    waiting = browser.get(where)
    assert waiting.status_code == 200 and "Shijhon is restarting" in waiting.text
    assert waiting.text.count('<p class="legal">') == 1  # the notices are on this page too
    assert "script-src 'self'" in waiting.headers["content-security-policy"]
    assert f'src="{PATH}/static/restart.js"' in waiting.text
    script = browser.get("static/restart.js")
    # Checked again on every page: never a file kept from before an upgrade.
    assert script.status_code == 200 and script.headers["cache-control"] == "no-cache"
    # Which run answers: asked by the waiting page, open like the sign-in page.
    run = Browser(world.server.base_url)
    try:
        alive = run.get("alive")
        assert alive.status_code == 200 and f'data-boot="{alive.text}"' in waiting.text
    finally:
        run.close()
    # Pressed again while it is under way: the waiting page, and nothing more.
    again = browser.post("restart", {"csrf": browser.csrf(), "next": f"{PATH}/catalog"})
    assert again.status_code == 303 and "/restarting?" in again.headers["location"]
    time.sleep(0.8)
    assert restarts == ["restart"] and world.app.restarting
    # The next run - or a run that is not restarting - sends the page on to where it began.
    world.app.restarting = False
    on = browser.get(where)
    assert on.status_code == 303 and on.headers["location"] == f"{PATH}/diagnostics"
    other = browser.get("restarting?boot=0000&next=https://elsewhere.example/")
    assert other.status_code == 303 and other.headers["location"] == f"{PATH}/diagnostics"


def test_restart_is_offered_where_a_restart_is_asked_for(
    world: DeliveryWorld, admin: Browser, restarts: list[str]
) -> None:
    """In the "Restart needed" banner and next to a catalog that waits for a restart -
    and nowhere where nothing would start Shijhon again after it stopped."""
    world.clear_sources()
    world.add_source(world.addon("Holder", catalog=FakeCatalog()))
    chosen = {"kind": "addon:Holder"}
    try:
        assert admin.submit("catalog", chosen).status_code == 303
        page = admin.get("catalog").text
        banner = page[page.index('class="banner"') : page.index("</header>") + 2000]
        assert "Restart needed" in banner and ">Restart Shijhon</button>" in banner
        assert f'name="next" value="{PATH}/catalog"' in banner
        assert "How to restart" not in page
        world.app.restarter = None  # as from source, with nothing that starts it again
        page = admin.get("catalog").text
        assert "How to restart" in page and "Restart Shijhon" not in page
        assert "docker compose restart" in admin.get("diagnostics").text
        refused = admin.post("restart", {"csrf": admin.csrf()})
        assert refused.status_code == 409
        assert "Nothing here starts Shijhon again after it stops" in refused.text
        assert "Shijhon was not restarted" in refused.text and "restart.js" not in refused.text
        assert refused.text.count('<p class="legal">') == 1
    finally:
        assert admin.submit("catalog", {"kind": "sample"}).status_code == 303
    assert restarts == []


def test_a_restart_that_would_not_come_back_is_refused_with_the_reason(
    world: DeliveryWorld, admin: Browser, restarts: list[str]
) -> None:
    """The configuration is read before anything is stopped: an error in it, or another
    address for Shijhon, is said on a page, and nothing is restarted. While Shijhon is
    stopping, a press says so."""
    reason = "the configuration has an error - in search.budget_seconds: too large"
    world.app.restart_check = lambda: reason
    try:
        refused = admin.post("restart", {"csrf": admin.csrf(), "next": f"{PATH}/catalog"})
        assert refused.status_code == 409 and "Shijhon was not restarted" in refused.text
        assert f"Nothing was stopped: {reason}. Correct it, then restart Shijhon." in refused.text
        assert f'<a class="btn" href="{PATH}/catalog">Back</a>' in refused.text
        assert "restart.js" not in refused.text
        time.sleep(0.7)
        assert restarts == [] and not world.app.restarting
        assert admin.get("diagnostics").status_code == 200  # (the session holds)
        world.app.restart_check = lambda: None
        background, world.app._background = world.app._background, None  # as while it stops
        try:
            stopping = admin.post("restart", {"csrf": admin.csrf()})
        finally:
            world.app._background = background
        assert stopping.status_code == 409
        assert "Shijhon is stopping. It was not restarted." in stopping.text
        assert restarts == [] and not world.app.restarting
        # ... also while the server still lets open requests end (a stop signal came).
        world.app.stopping = lambda: True
        try:
            draining = admin.post("restart", {"csrf": admin.csrf()})
        finally:
            world.app.stopping = None
        assert draining.status_code == 409
        assert "Shijhon is stopping. It was not restarted." in draining.text
        time.sleep(0.7)
        assert restarts == [] and not world.app.restarting
    finally:
        world.app.restart_check = None


def test_a_catalog_chosen_on_the_dashboard_starts_with_one_press(
    world: DeliveryWorld, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """No catalog yet: an add-on is added, its catalog chosen, and the page offers the
    restart that starts it, next to "Not connected yet"."""
    with delivery_world(world.nd, tmp_path_factory.mktemp("first-catalog")) as fresh:
        asked: list[str] = []
        fresh.app.restarter = lambda: asked.append("restart")
        fresh.add_source(fresh.addon("Holder", catalog=FakeCatalog()))
        admin = Browser(fresh.server.base_url)
        try:
            assert admin.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
            assert "Restart Shijhon" not in admin.get("catalog").text
            assert admin.submit("catalog", {"kind": "addon:Holder"}).status_code == 303
            page = admin.get("catalog").text
            status = page[page.index('id="status-title"') :]
            status = status[: status.index("</section>")]
            assert "Not connected yet: the catalog starts when Shijhon restarts" in status
            assert ">Restart Shijhon</button>" in status and "Check now" not in status
            pressed = admin.submit("catalog", {}, "restart")
            assert pressed.status_code == 303 and pressed.headers["location"].endswith("catalog")
            time.sleep(0.8)
            assert asked == ["restart"]
        finally:
            admin.close()


def test_the_add_ons_page_offers_an_add_on_s_catalog_while_none_is_chosen(
    world: DeliveryWorld, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """No catalog chosen: the Add-ons page says that apps show only the library, marks the
    add-ons that supply a catalog, and "Use its catalog" saves that choice and restarts
    Shijhon. A new add-on with a catalog points to that button."""
    with delivery_world(world.nd, tmp_path_factory.mktemp("offered-catalog")) as fresh:
        asked: list[str] = []
        holder = fresh.add_source(fresh.addon("Holder", catalog=FakeCatalog()))
        plain = fresh.add_source(fresh.addon("Plain"))
        admin = Browser(fresh.server.base_url)
        try:
            assert admin.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
            page = html.unescape(admin.get("addons").text)
            assert "No catalog chosen" in page
            assert "Apps show only your library until a catalog is chosen." in page
            mine, others = page.split(f'id="addon-{holder}"', 1)[1].split(f'id="addon-{plain}"', 1)
            assert "Has a catalog" in mine and "Has a catalog" not in others
            assert f'action="{PATH}/addons/{holder}/catalog"' in mine
            assert f"addons/{plain}/catalog" not in page
            # Where nothing starts Shijhon again, the button says the catalog waits for it.
            assert "Apps show it after Shijhon restarts." in mine
            fresh.app.restarter = lambda: asked.append("restart")
            mine = html.unescape(admin.get("addons").text).split(f'id="addon-{holder}"', 1)[1]
            assert "Shijhon restarts to connect it; songs playing may stop." in mine
            # A new add-on with a catalog: the confirmation points to the button.
            shelf = fresh.addon("Shelf", catalog=FakeCatalog(), resources=("search", "catalog"))
            added = admin.submit("addons", {"manifest": shelf.base_url, "reach": "loopback"})
            assert added.status_code == 303 and "#addon-" in added.headers["location"]
            assert (
                "Shelf added under Catalog only. It supplies a catalog: press Use its catalog"
                " on its row to show it in apps."
            ) in html.unescape(admin.get("addons").text)
            # One press: the choice is saved, and Shijhon restarts, then shows the catalog.
            pressed = admin.submit("addons", {}, f"addons/{holder}/catalog")
            assert pressed.status_code == 303
            where = pressed.headers["location"]
            assert "/restarting?" in where and where.endswith("catalog")
            time.sleep(0.8)
            assert asked == ["restart"]
            assert saved_rows(fresh, "catalog") == {
                "kind": '"addon"',
                "addon": '"Holder"',
                "(adapter)": '"addon"',
            }
            fresh.app.restarting = False
            page = html.unescape(admin.get("addons").text)
            assert "No catalog chosen" not in page and "Use its catalog<" not in page
            assert "Catalog after a restart" in page.split(f'id="addon-{holder}"', 1)[1]
            # A press from a page loaded before changes nothing.
            stale = admin.post(f"addons/{plain}/catalog", {"csrf": admin.csrf()})
            assert stale.status_code == 303
            assert "a catalog is chosen already" in admin.get("addons").text
            assert saved_rows(fresh, "catalog")["addon"] == '"Holder"'
        finally:
            admin.close()


# --- add-ons ------------------------------------------------------------------------------


def test_an_addon_not_for_downloads_says_so_on_its_row(
    world: DeliveryWorld, admin: Browser
) -> None:
    """The manifest's ``allowDownloads: 0``: a short note on that add-on's row."""
    world.clear_sources()
    shy, plain = world.addon("NotForDownloads"), world.addon("ForDownloads")
    shy.manifest_extra = {"allowDownloads": 0}
    try:
        first, second = world.add_source(shy), world.add_source(plain)
        page = admin.get("addons").text
        mine, others = page.split(f'id="addon-{first}"', 1)[1].split(f'id="addon-{second}"', 1)
        note = "Not used for downloads (the add-on asks this)"
        assert note in mine and note not in others
    finally:
        world.clear_sources()


def test_addons_are_added_ordered_switched_and_set(world: DeliveryWorld, admin: Browser) -> None:
    world.clear_sources()
    keep = world.addon("Keeper")
    world.add_source(keep)
    addon = world.addon("Dashy", settings=[QUALITY])
    sources = world.services.sources
    try:
        refused = admin.submit("addons", {"manifest": addon.base_url, "reach": "public"})
        assert refused.status_code == 400 and "no add-on answers" in refused.text
        assert admin.submit("addons", {"manifest": "not a url"}).status_code == 400
        added = admin.submit("addons", {"manifest": addon.base_url, "reach": "loopback"})
        assert added.status_code == 303
        page = admin.get("addons").text
        assert "Dashy added at the end of the list." in page
        assert "Version <code>1.0.0</code>" in page
        # Its manifest was read when it was added: the page does not ask for it again.
        assert len(addon.requests("manifest")) == 1
        names = [s.name for s in world.server.call(sources.enabled)]
        assert names == ["Keeper", "Dashy"]
        again = admin.submit("addons", {"manifest": addon.base_url, "reach": "loopback"})
        assert "is in the list already" in again.text
        dashy = next(s for s in world.server.call(sources.enabled) if s.name == "Dashy")
        action = f"addons/{dashy.id}/settings"
        fields = admin.form("addons", action)
        assert fields["setting.quality"] == "6"  # the manifest's default
        quality = row_of(admin.get("addons").text, f"addon-{dashy.id}-s-quality")
        assert '<option value="5">MP3 320</option>' in quality
        saved = admin.submit("addons", {"setting.quality": "5", "budget_seconds": "3,5"}, action)
        assert saved.status_code == 303
        dashy = next(s for s in world.server.call(sources.enabled) if s.name == "Dashy")
        assert dashy.budget == 3.5 and dashy.addon.settings == {"quality": "5"}
        bad = admin.submit("addons", {"budget_seconds": "0"}, action)
        assert bad.status_code == 400 and "Dashy settings not saved" in bad.text
        assert "Enter a number above 0, up to 600." in bad.text
        # Its own "slow after": empty is Playback's.
        assert admin.form("addons", action)["slow_after"] == ""
        assert admin.submit("addons", {"slow_after": "3"}, action).status_code == 303
        dashy = next(s for s in world.server.call(sources.enabled) if s.name == "Dashy")
        assert dashy.slow_after == 3.0 and dashy.budget == 3.5
        assert admin.form("addons", action)["slow_after"] == "3"
        bad = admin.submit("addons", {"slow_after": "0,5"}, action)
        assert bad.status_code == 400 and "Enter a number from 1 to 10." in bad.text
        assert admin.submit("addons", {"slow_after": ""}, action).status_code == 303
        dashy = next(s for s in world.server.call(sources.enabled) if s.name == "Dashy")
        assert dashy.slow_after is None
        # Its own limits on what Shijhon sends it: empty is the installation's.
        fields = admin.form("addons", action)
        own = ("requests_per_second", "request_burst", "audio_openings")
        assert [fields[name] for name in own] == ["", "", ""]
        addons_page = admin.get("addons").text
        limits_row = row_of(addons_page, f"addon-{dashy.id}-requests-per-second")
        assert "/s, from Playback" in limits_row and "is-modified" not in limits_row
        assert ">Requests a second</label>" in limits_row
        assert not units_said_twice(addons_page)
        saved = admin.submit(
            "addons", {"requests_per_second": "7,5", "request_burst": "12"}, action
        )
        assert saved.status_code == 303
        dashy = next(s for s in world.server.call(sources.enabled) if s.name == "Dashy")
        assert dashy.budget == 3.5 and dashy.addon.settings == {"quality": "5"}  # kept
        shared = sources.paces.defaults
        assert dashy.pace is not None
        assert dashy.pace.limits == Limits(7.5, 12, shared.audio_openings)
        fields = admin.form("addons", action)
        assert [fields[name] for name in own] == ["7.5", "12", ""]
        for name, value in (
            ("requests_per_second", "-1"),
            ("request_burst", "0"),
            ("request_burst", "2.5"),
            ("audio_openings", "1001"),
        ):
            bad = admin.submit("addons", {name: value}, action)
            assert bad.status_code == 400 and "Dashy settings not saved" in bad.text, name
        cleared = admin.submit(
            "addons",
            {"requests_per_second": "", "request_burst": "", "audio_openings": "0"},
            action,
        )
        assert cleared.status_code == 303
        dashy = next(s for s in world.server.call(sources.enabled) if s.name == "Dashy")
        assert dashy.pace is not None
        assert dashy.pace.limits == Limits(shared.requests_per_second, shared.request_burst, 0)
        keeper = next(s for s in world.server.call(sources.enabled) if s.name == "Keeper")
        assert post_plan(admin, plan([dashy.id], [keeper.id])).status_code == 200
        assert [s.name for s in world.server.call(sources.enabled)] == ["Dashy", "Keeper"]
        off = admin.post(f"addons/{dashy.id}/enabled", {"enabled": "false", "csrf": admin.csrf()})
        assert off.status_code == 303
        assert [s.name for s in world.server.call(sources.enabled)] == ["Keeper"]
        assert 'aria-checked="false" aria-label="Dashy enabled"' in admin.get("addons").text
        admin.post(f"addons/{dashy.id}/enabled", {"enabled": "true", "csrf": admin.csrf()})
        removed = admin.post(f"addons/{dashy.id}/remove", {"csrf": admin.csrf()})
        assert removed.status_code == 303
        assert [s.name for s in world.server.call(sources.enabled)] == ["Keeper"]
        assert "Dashy removed." in admin.get("addons").text
    finally:
        world.clear_sources()


def test_the_plan_is_saved_in_steps_and_addons_are_switched_together(
    world: DeliveryWorld, admin: Browser
) -> None:
    """The Add-ons page hands its script the plan: the add-ons asked for audio in their
    steps. A saved plan gives each add-on its place, whether it starts with the one before
    it, and its step's time, and saves whether add-ons are asked which have the song ready.
    A plan that leaves out or repeats an add-on, has an empty step or a time that does not
    fit saves nothing, and the page, loaded again, says why."""
    world.clear_sources()
    ids = [world.add_source(world.addon(name)) for name in ("One", "Two", "Three", "Four")]
    sources = world.services.sources
    settings = world.services.deliverer.settings
    handover = settings.ready_handover_seconds

    def on() -> list[str]:
        return [s.name for s in world.server.call(sources.enabled)]

    def stored() -> list[tuple[str, int, float | None]]:
        return [(s.name, s.step, s.step_seconds) for s in world.server.call(sources.stored)]

    def post(path: str, fields: dict[str, str]) -> httpx.Response:
        return admin.post(path, {**fields, "csrf": admin.csrf()})

    try:
        page = admin.get("addons").text
        assert f'src="{PATH}/static/addon_plan.js" defer>' in page
        assert "addons.js" not in page and "data-reorder" not in page
        assert "source-move" not in page and "/move" not in page  # no arrows
        assert '<ol class="chain">' in page
        shown = plan_of(page)
        assert steps_of(page) == [["One"], ["Two"], ["Three"], ["Four"]]
        assert [step["seconds"] for step in shown["steps"]] == [2.5] * 4  # Playback's time
        assert (shown["count"], shown["checks"], shown["readonly"]) == (4, False, False)
        assert shown["action"] == f"{PATH}/addons/plan" and shown["csrf"] == admin.csrf()
        assert 'data-preset="fastest"' in page and 'data-preset="few"' in page
        # None of these add-ons can say whether it has a song ready: no switch for it.
        assert shown["checking"] == [] and "plan-checks-switch" not in page
        assert 'data-preset="ready"' not in page
        # Four and One start together, then Two, then Three.
        saved = post_plan(admin, plan([ids[3], ids[0]], [ids[1]], [ids[2]], seconds=4))
        assert saved.status_code == 200 and saved.json() == {"saved": True}
        assert on() == ["Four", "One", "Two", "Three"]
        assert stored() == [
            ("Four", 1, 4.0),
            ("One", 1, 4.0),
            ("Two", 2, 4.0),
            ("Three", 3, 4.0),
        ]
        assert [s.step for s in world.server.call(sources.enabled)] == [1, 1, 2, 3]
        page = admin.get("addons").text
        assert steps_of(page) == [["Four", "One"], ["Two"], ["Three"]]
        assert "Plan not saved" not in page
        listed = page[page.index('id="order-title"') :]
        numbers = re.findall(r'<span class="source-order">(\d+)</span>', listed)
        assert [int(n) for n in numbers] == [1, 1, 2, 3]  # each add-on's step
        # Each step its own time; asked which have the song ready, a ready one takes over
        # after 1.5 s.
        timed = {
            "steps": [
                {"seconds": 2, "addons": [ids[0]]},
                {"seconds": 6.5, "addons": [ids[1], ids[2], ids[3]]},
            ],
            "checks": True,
            "handover": 1.5,
        }
        assert post_plan(admin, timed).status_code == 200
        assert stored() == [
            ("One", 1, 2.0),
            ("Two", 2, 6.5),
            ("Three", 2, 6.5),
            ("Four", 2, 6.5),
        ]
        assert (settings.ready_checks, settings.ready_handover_seconds) == (True, 1.5)
        rows = saved_rows(world, "delivery")
        assert (rows["ready_checks"], rows["ready_handover_seconds"]) == ("true", "1.5")
        page = admin.get("addons").text
        assert (plan_of(page)["checks"], plan_of(page)["handover"]) == (True, 1.5)
        # Switched on, it is shown (and open) even with no add-on that can answer.
        assert '<details class="plan-more" open>' in page and "none of yours is" in page
        assert 'role="switch" aria-checked="true" aria-label="Ask which' in page
        before = _state(world)
        for sent in (
            plan([ids[0]], [ids[1]], [ids[2]]),  # Four left out
            plan([ids[0], ids[0]], [ids[1]], [ids[2]], [ids[3]]),  # One twice
            plan([ids[0]], [ids[1]], [ids[2]], [ids[3]], [99999]),  # not in the list
            plan([], [ids[0], ids[1], ids[2], ids[3]]),  # an empty step
            plan([ids[0], ids[1], ids[2], ids[3]], seconds=0),
            plan([ids[0], ids[1], ids[2], ids[3]], seconds=601),
            plan([ids[0], ids[1], ids[2], ids[3]], checks=True, handover=601),
            plan([ids[0], ids[1], ids[2], ids[3]], checks=True, handover=-1),
            '{"steps": [{"seconds": NaN, "addons": ' + json.dumps(ids) + "}],"
            ' "checks": false, "handover": 1}',  # not a number
            {"steps": [{"seconds": 3, "addons": ids}]},  # no checks, no handover
            "not a plan",
        ):
            refused = post_plan(admin, sent)
            assert refused.status_code == 409 and refused.json() == {"saved": False}, sent
            assert _state(world) == before, sent
        assert (settings.ready_checks, settings.ready_handover_seconds) == (True, 1.5)
        assert "Plan not saved" in admin.get("addons").text
        assert "Plan not saved" not in admin.get("addons").text  # said once
        # Back to the configuration's: nothing of the checks stays saved.
        assert post_plan(admin, plan(*[[i] for i in ids], handover=handover)).status_code == 200
        assert not {"ready_checks", "ready_handover_seconds"} & set(saved_rows(world, "delivery"))
        assert not settings.ready_checks
        # All off, all on.
        assert post("addons/enabled", {"enabled": "false"}).status_code == 303
        assert on() == [] and "Every add-on is off." in admin.get("addons").text
        assert post("addons/enabled", {"enabled": "true"}).status_code == 303
        assert on() == ["One", "Two", "Three", "Four"]
        assert "Every add-on is on." in admin.get("addons").text
    finally:
        post_plan(admin, plan(*[[i] for i in ids], handover=handover))
        world.clear_sources()


def test_the_plan_offers_ready_checks_for_addons_that_can_answer(
    world: DeliveryWorld, admin: Browser
) -> None:
    """The ready checks are offered (under "More options", closed while off) only when an
    add-on in the plan declares it can say whether it has a song ready, and name it."""
    world.clear_sources()
    world.add_source(world.addon("Plain"))
    world.add_source(world.addon("Readier", resources=("stream", "isrc", "availability")))
    try:
        admin.get("addons")  # (the manifests are read)
        page = admin.get("addons").text
        assert plan_of(page)["checking"] == ["Readier"]
        assert '<details class="plan-more">' in page  # closed: the checks are off
        assert "plan-checks-switch" in page and 'aria-checked="false"' in page
        assert "Only add-ons built with this check can answer it: Readier." in page
        assert 'data-preset="ready"' in page
    finally:
        world.clear_sources()


def test_catalog_only_addons_are_listed_on_their_own(world: DeliveryWorld, admin: Browser) -> None:
    """An add-on whose manifest declares no ``stream`` is a catalog only: listed in its
    own section, without a place in the order or the settings that only matter for audio.
    One whose manifest cannot be read stays among the others, with its problem."""
    world.clear_sources()
    first = world.add_source(world.addon("Audio One"))
    shelf = world.add_source(world.addon("Shelf", resources=("search", "catalog")))
    gone = world.addon("Unread", resources=("search", "catalog"))
    unread = world.add_source(gone)
    second = world.add_source(world.addon("Audio Two"))
    sources = world.services.sources

    def order() -> list[int]:
        return [s.id for s in world.server.call(sources.stored)]

    def section(page: str, title: str) -> str:
        start = page.index(f">{title}</h2>")
        return page[start : page.index("</section>", start)]

    try:
        gone.stop()
        page = html.unescape(admin.get("addons").text)
        audio, shelves = section(page, "Your add-ons"), section(page, "Catalog only")
        assert "<h3>Shelf</h3>" in shelves and "<h3>Shelf</h3>" not in audio
        assert "they have no place in the order" in shelves
        for name in ("Audio One", "Unread", "Audio Two"):
            assert f"<h3>{name}</h3>" in audio and f"<h3>{name}</h3>" not in shelves
        assert "Manifest unreachable:" in audio
        # Numbered by their steps among the add-ons asked for audio; the catalog only has
        # no number, no place in the plan and no line joining it to the others.
        numbers = re.findall(r'<span class="source-order">(\d+)</span>', audio)
        assert [int(n) for n in numbers] == [1, 2, 3]
        assert not re.search(r'<span class="source-order">\d', shelves)
        assert '<ol class="chain chain-unordered">' in shelves
        assert '<ol class="chain">' in audio
        assert steps_of(admin.get("addons").text) == [["Audio One"], ["Unread"], ["Audio Two"]]
        # Its settings: a catalog's - its name, address and network, its request limits.
        shown = folds(shelves)
        assert {f"addon-{shelf}-{n}" for n in ("name", "reach", "manifest")} <= shown.outside
        assert {f"addon-{shelf}-requests-per-second", f"addon-{shelf}-request-burst"} <= (
            shown.inside
        )
        for audio_only in ("audio-openings", "downloads", "preparations", "capacity-group"):
            assert f"addon-{shelf}-{audio_only}" not in shown.inside | shown.outside
        assert "request timeout or Playback's limits per add-on" in html.unescape(shelves)
        assert "Time for a download" not in shelves and "one address" not in shelves
        assert f"addon-{first}-budget" in folds(audio).inside
        # Its own time stays, as a catalog's: playlist imports wait that long for it.
        assert f"addon-{shelf}-budget" in shown.inside
        timed = row_of(shelves, f"addon-{shelf}-budget")
        assert ">Time for catalog answers<" in timed and "from Catalog" in timed
        saved = admin.submit(
            "addons", {"request_burst": "3", "budget_seconds": "40"}, f"addons/{shelf}/settings"
        )
        assert saved.status_code == 303
        kept = stored_addon(world, shelf)
        assert kept.limits.request_burst == 3 and kept.budget == 40
        assert "Time for catalog answers 40 s" in html.unescape(admin.get("addons").text)
        # The plan holds the add-ons asked for audio; the catalog only follows them.
        assert order() == [first, shelf, unread, second]
        moved = post_plan(admin, plan([unread], [second, first]))
        assert moved.status_code == 200 and moved.json() == {"saved": True}
        assert order() == [unread, shelf, second, first]  # the catalog only keeps its place
        assert stored_addon(world, shelf).budget == 40  # its time for catalog answers stays
        refused = post_plan(admin, plan([unread], [second, first], [shelf]))
        assert refused.status_code == 409
        assert order() == [unread, shelf, second, first]
        # The catalog still offers it; the add-ons without a catalog it does not, nor the
        # one whose manifest can't be read.
        catalog = row_of(html.unescape(admin.get("catalog").text), "catalog-kind")
        assert '<option value="addon:Shelf">Shelf</option>' in catalog
        assert "Audio One" not in catalog and "Unread" not in catalog
    finally:
        world.clear_sources()


def test_a_renamed_addon_keeps_its_key_and_the_settings_that_name_it(
    world: DeliveryWorld, admin: Browser
) -> None:
    """A rename changes the add-on's name alone: its key stays, its place in the plan too,
    and names stay unique."""
    world.clear_sources()
    keeper = world.add_source(world.addon("Keeper"))
    world.add_source(world.addon("Taken"))
    action = f"addons/{keeper}/settings"
    key = stored_addon(world, keeper).key
    try:
        for name, problem in (
            ("Taken", "Another add-on has this name. Choose another."),
            ("", "Enter a name."),
            ("x" * 101, "Enter up to 100 characters, on one line."),
            ("Two\nlines", "Enter up to 100 characters, on one line."),
        ):
            refused = admin.submit("addons", {"name": name}, action)
            assert refused.status_code == 400 and problem in html.unescape(refused.text), name
        assert stored_addon(world, keeper).name == "Keeper"
        renamed = admin.submit("addons", {"name": "  Keeper Two "}, action)
        assert renamed.status_code == 303
        stored = stored_addon(world, keeper)
        assert (stored.name, stored.key) == ("Keeper Two", key)
        page = admin.get("addons").text
        assert steps_of(page) == [["Keeper Two"], ["Taken"]]
        page = html.unescape(page)
        assert "Keeper renamed to Keeper Two." in page and "Restart needed" not in page
        # A form made before the rename is older than the add-on: not saved.
        stale = admin.form("addons", action)
        admin.submit("addons", {"name": "Keeper Three"}, action)
        old = admin.post(action, {**stale, "name": "Keeper Four"})
        assert old.status_code == 409 and stored_addon(world, keeper).name == "Keeper Three"
    finally:
        world.clear_sources()


# Declared settings of every kind, some without a default.
BITRATE = {"key": "bitrate", "label": "Bitrate", "type": "number", "default": 320}
LOSSLESS = {"key": "lossless", "label": "Lossless", "type": "toggle"}
CODEC = {
    "key": "codec",
    "label": "Codec",
    "type": "select",
    "options": [{"value": "flac", "label": "FLAC"}, {"value": "opus", "label": "Opus"}],
}
MIRRORS = {"key": "mirrors", "label": "Mirrors", "type": "text"}


def stored_addon(world: DeliveryWorld, source_id: int) -> StoredSource:
    return next(s for s in world.server.call(world.services.sources.stored) if s.id == source_id)


def test_a_new_host_gets_none_of_the_old_ones_secrets(world: DeliveryWorld, admin: Browser) -> None:
    """Changing an add-on's address to another host keeps only the settings its manifests
    declare plain: its secrets (declared so, or named like a key) and anything no manifest
    declares go, unless typed again in the same form - also when the old manifest cannot be
    read."""
    world.clear_sources()
    badge = {"key": "badge", "label": "Badge", "type": "password"}  # a secret by its type only
    level = {"key": "level", "label": "Level", "type": "number"}
    old = world.addon("Mover", settings=[QUALITY, API_KEY, badge, level])
    # The same add-on, elsewhere - whose manifest calls the badge plain text.
    plain = {**badge, "type": "text", "secret": False}
    new = world.addon("Mover", settings=[QUALITY, API_KEY, plain, level])
    stored = {
        "quality": "5",
        "region": "eu",  # declared by neither
        "apiKey": SECRET_SETTING,
        "session": SECRET_KEY_2,  # named like a secret
        "badge": "4711",
        "level": 256,  # not entered on the form: kept unshown
    }
    source = world.add_source(old, settings=stored)
    action = f"addons/{source}/settings"
    try:
        # Another address at the same host: all stay.
        same = admin.submit("addons", {"manifest": f"{old.base_url}/?v=2"}, action)
        assert same.status_code == 303
        assert stored_addon(world, source).settings == stored
        # Another host (here another port): only what is plain stays, and what is typed
        # again in the same form - which stays unshown there, whatever the new manifest
        # declares it (it was typed into a write-only field).
        moved = admin.submit(
            "addons",
            {
                "manifest": new.base_url,
                "setting.apiKey": "typed-again-7",
                "setting.badge": "9911",
                "setting.level": "192",  # entered again in the same form: it goes along
            },
            action,
        )
        assert moved.status_code == 303
        assert stored_addon(world, source).settings == {
            "quality": "5",
            "apiKey": "typed-again-7",
            "badge": "9911",
            "level": 192,
        }
        page = admin.get("addons").text
        assert "2 setting(s) that may be secret were removed" in page
        assert "9911" not in page and 'value="192"' not in page
        assert 'type="password"' in row_of(page, f"addon-{source}-s-badge")
        # ... also when its manifest then offers it as one of its choices.
        new.settings = [QUALITY, API_KEY, {**badge, "type": "select", "options": ["9911", "x"]}]
        world.app.dashboard.checks.forget(source)
        chosen = row_of(admin.get("addons").text, f"addon-{source}-s-badge")
        assert "none of these (kept)" in chosen
        assert '<option value="9911" selected>' not in chosen
        assert admin.submit("addons", {"budget_seconds": "2"}, action).status_code == 303
        assert stored_addon(world, source).settings["badge"] == "9911"
        new.settings = [QUALITY, API_KEY, plain, level]
        world.app.dashboard.checks.forget(source)
        # Its manifest unreadable now: moved again, nothing is known to be plain.
        new.stop()
        world.app.dashboard.checks.forget(source)
        back = admin.submit("addons", {"manifest": old.base_url}, action)
        assert back.status_code == 303
        assert stored_addon(world, source).settings == {}
        for response in admin.seen:
            assert SECRET_SETTING not in response.text and SECRET_KEY_2 not in response.text
    finally:
        world.clear_sources()


def test_a_typed_secret_is_never_stored_without_its_mark(
    world: DeliveryWorld, admin: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An add-on's settings and the marks of which may be shown are
    saved in one transaction. A save whose marks cannot be written stores nothing - so a
    later manifest offering the secret among its choices never finds it stored unmarked."""
    from shijhon.dashboard.saved import SavedSettings

    world.clear_sources()
    badge = {"key": "badge", "label": "Badge", "type": "password"}
    addon = world.addon("Marked", settings=[QUALITY, badge])
    source = world.add_source(addon, settings={"quality": "5", "badge": "4711"})
    action = f"addons/{source}/settings"

    async def fails(*args: object, **kwargs: object) -> None:
        raise OSError("disk full")

    try:
        with monkeypatch.context() as patched:
            patched.setattr(SavedSettings, "write", fails)
            patched.setattr(SavedSettings, "put", fails)
            refused = admin.submit("addons", {"setting.badge": "9911"}, action)
        assert refused.status_code == 500
        assert stored_addon(world, source).settings == {"quality": "5", "badge": "4711"}
        assert str(source) not in saved_rows(world, "addon-shown")
        # The same save, written: the secret and its mark are both there.
        assert admin.submit("addons", {"setting.badge": "9911"}, action).status_code == 303
        assert stored_addon(world, source).settings["badge"] == "9911"
        assert "hidden:" in saved_rows(world, "addon-shown")[str(source)]
        addon.settings = [QUALITY, {**badge, "type": "select", "options": ["9911", "x"]}]
        world.app.dashboard.checks.forget(source)
        chosen = row_of(admin.get("addons").text, f"addon-{source}-s-badge")
        assert '<option value="9911" selected>' not in chosen
    finally:
        world.clear_sources()


def test_a_form_older_than_the_addon_is_not_saved(world: DeliveryWorld, admin: Browser) -> None:
    """Saves of one add-on run one at a time, and a form made before a change of the
    add-on (a save, a move, another manifest) is not saved: a budget from a page loaded
    before a move brings back none of the settings the move removed, nor does a field a
    new manifest calls secret."""
    world.clear_sources()
    tier_text = {"key": "tier", "label": "Tier", "type": "text", "secret": False}
    tier_secret = {"key": "tier", "label": "Tier", "type": "password"}
    old = world.addon("Racer", settings=[QUALITY, API_KEY, tier_text])
    new = world.addon("Racer", settings=[QUALITY, API_KEY, tier_secret])
    new.manifest_delay = 1.0  # the move reads the new host's manifest for a while
    stored = {"quality": "5", "apiKey": SECRET_SETTING}
    source = world.add_source(old, settings=stored)
    action = f"addons/{source}/settings"
    try:
        # (Typed into its plain field: shown from then on.)
        assert admin.submit("addons", {"setting.tier": "gold-7"}, action).status_code == 303
        stale = admin.form("addons", action)  # a page loaded before the move
        assert stale["setting.tier"] == "gold-7" and stale["version"]
        moving = admin.form("addons", action) | {"manifest": new.base_url}
        results: list[int] = []
        mover = threading.Thread(
            target=lambda: results.append(admin.post(action, moving).status_code)
        )
        mover.start()
        time.sleep(0.3)  # the move is reading the new manifest, holding the add-on
        refused = admin.post(action, stale | {"budget_seconds": "5"})
        mover.join()
        assert results == [303] and refused.status_code == 409
        assert "Racer settings not saved" in refused.text
        saved = stored_addon(world, source)
        assert saved.budget is None and saved.settings == {"quality": "5"}
        # The old form once more, the move done: still refused (its tier field was plain).
        again = admin.post(action, stale)
        assert again.status_code == 409 and stored_addon(world, source).settings == {"quality": "5"}
        # A form made now saves.
        assert admin.submit("addons", {"budget_seconds": "5"}, action).status_code == 303
        assert stored_addon(world, source).budget == 5
        for response in admin.seen:
            assert SECRET_SETTING not in response.text
        assert "gold-7" not in admin.get("addons").text  # a secret there now: never shown
    finally:
        world.clear_sources()


def test_a_form_older_than_its_manifest_is_not_saved(world: DeliveryWorld, admin: Browser) -> None:
    """A new version of the add-on's manifest (here another default) read since the form
    was made: the form is not saved, so an old default is not saved as a choice."""
    world.clear_sources()
    quality = dict(QUALITY)
    addon = world.addon("Versioned", settings=[quality])
    source = world.add_source(addon)
    action = f"addons/{source}/settings"
    checks = world.app.dashboard.checks
    try:
        old = admin.form("addons", action)
        quality["default"] = "5"  # the add-on's new version
        checks.every = 0
        admin.get("addons")  # another page reads the manifest again
        refused = admin.post(action, old | {"budget_seconds": "4"})
        assert refused.status_code == 409
        assert (
            stored_addon(world, source).settings == {}
            and stored_addon(world, source).budget is None
        )
    finally:
        checks.every = 60
        world.clear_sources()


def test_a_form_save_keeps_what_was_not_changed(world: DeliveryWorld, admin: Browser) -> None:
    """A save stores only the settings changed on the form, as their kind (a number, on or
    off): defaults are neither dropped nor frozen, lists and tables are kept."""
    world.clear_sources()
    addon = world.addon("Typed", settings=[QUALITY, BITRATE, LOSSLESS, CODEC, MIRRORS])
    stored = {
        "quality": "6",  # the manifest's default, set explicitly (the configuration file)
        "bitrate": 256,
        "lossless": True,
        "mirrors": ["a.example.invalid", "b.example.invalid"],  # a list on a text setting
        "extra": {"depth": 2},  # not declared
    }
    source = world.add_source(addon, settings=stored)
    action = f"addons/{source}/settings"
    try:
        page = admin.get("addons").text
        mirrors = row_of(page, f"addon-{source}-s-mirrors")
        assert "Set in the configuration file" in mirrors and "not sent to the add-on" in mirrors
        assert 'name="setting.mirrors"' not in mirrors
        assert "Not sent to the add-on: extra, mirrors (a list or a table" in page
        assert "The add-on&#39;s default" in row_of(page, f"addon-{source}-s-codec")
        assert admin.submit("addons", {"budget_seconds": "4"}, action).status_code == 303
        typed = stored_addon(world, source)
        assert typed.budget == 4 and typed.settings == stored  # codec not frozen either
        assert type(typed.settings["bitrate"]) is int and typed.settings["lossless"] is True
        # The bitrate came from the file, not through this form: kept, not shown.
        bitrate = row_of(page, f"addon-{source}-s-bitrate")
        assert 'type="password"' in bitrate and "256" not in bitrate
        changes = {"setting.bitrate": "192", "setting.lossless": "false", "setting.codec": "opus"}
        assert admin.submit("addons", changes, action).status_code == 303
        assert stored_addon(world, source).settings == {
            **stored,
            "bitrate": 192,
            "lossless": False,
            "codec": "opus",
        }
        # Removed, its field is an ordinary one: a number typed there is shown again.
        assert admin.submit("addons", {"setting.bitrate-clear": "true"}, action).status_code == 303
        assert "bitrate" not in stored_addon(world, source).settings
        assert 'value="320"' in row_of(admin.get("addons").text, f"addon-{source}-s-bitrate")
        assert admin.submit("addons", {"setting.bitrate": "128"}, action).status_code == 303
        assert stored_addon(world, source).settings["bitrate"] == 128
        assert 'value="128"' in row_of(admin.get("addons").text, f"addon-{source}-s-bitrate")
        # Changed behind the form (the configuration file's list applied): not shown again.
        world.server.call(
            lambda: world.services.sources.update(source, settings={**stored, "bitrate": 96})
        )
        hidden = row_of(admin.get("addons").text, f"addon-{source}-s-bitrate")
        assert 'type="password"' in hidden and 'value="96"' not in hidden
        world.server.call(
            lambda: world.services.sources.update(source, settings={**stored, "bitrate": 128})
        )
        # Set back to the add-on's default: its own default applies.
        assert admin.submit("addons", {"setting.bitrate": "320"}, action).status_code == 303
        assert "bitrate" not in stored_addon(world, source).settings
    finally:
        world.clear_sources()


def test_a_file_list_that_is_not_applied_says_so(world: DeliveryWorld, admin: Browser) -> None:
    """Once the dashboard keeps the add-on list, a small note at the end of the page says
    the file's is not applied, whether or not it differs, and offers it back."""
    world.clear_sources()
    addon = world.addon("Filed")
    source = world.add_source(addon)
    app = world.app
    configured = app.configured
    dashboard = app.dashboard
    assert dashboard.saved is not None
    saved = dashboard.saved
    listed = AddonSettings(name="Filed", base_url=addon.base_url, reach="loopback")
    try:
        app.configured = configured.model_copy(update={"addons": [listed]})
        world.server.call(lambda: saved.take_addons("tester"))
        page = admin.get("addons").text
        # A small note at the end of the page, with the way back to the file's list.
        note = page[page.index('<p class="page-note') :]
        assert "The configuration file also lists add-ons; this list" in note
        assert ">Use the file's list after a restart</button>" in note
        assert "notice-warn" not in page
        world.server.call(lambda: world.services.sources.update(source, budget_seconds=7))
        page = admin.get("addons").text
        assert "notice-warn" not in page and "also lists add-ons; this list" in page
    finally:
        app.configured = configured
        world.server.call(lambda: saved.hand_back_addons("tester"))
        world.clear_sources()


def test_the_token_service_headers_stay_with_its_host(world: DeliveryWorld, admin: Browser) -> None:
    app = world.app
    configured = app.configured
    catalog = configured.catalog.model_copy(
        update={
            "token_file": None,
            "token_url": SecretStr("https://tokens.example.invalid/issue"),
            "token_headers": {"x-api-key": SecretStr(SECRET_TOKEN)},
        }
    )
    try:
        app.configured = configured.model_copy(update={"catalog": catalog})
        assert "Not sent:" not in admin.get("catalog").text
        other = "https://other.example.invalid/issue"
        assert admin.submit("catalog", {"token_url": other}).status_code == 303
        page = admin.get("catalog").text
        assert "Not sent: Token service headers" in page and SECRET_TOKEN not in page
    finally:
        admin.submit("catalog", {"token_url-clear": "true"})
        app.configured = configured
    assert saved_rows(world, "catalog") == {}


def test_a_saved_key_does_not_follow_its_service_to_another_host(
    world: DeliveryWorld, admin: Browser
) -> None:
    """A key saved here for a service is removed when
    the service's address is saved on another host without the key, and the page says so."""
    from pydantic import BaseModel

    from shijhon.catalog import plugin
    from shijhon.dashboard.saved import BOUND

    class KeyedSettings(BaseModel):
        service: str | None = None
        service_key: SecretStr | None = None

    plugin.register(
        "keyed",
        plugin.Adapter(
            label="Keyed",
            build=lambda settings, context: None,  # type: ignore[arg-type, return-value]
            settings=KeyedSettings,
            words={
                "service": plugin.Words("Service"),
                "service_key": plugin.Words("Service key"),
            },
            bound={"service_key": "service"},
        ),
    )
    try:
        form = {"kind": "keyed", "shown-kind": "keyed", "service_key": SECRET_TOKEN}
        one = "https://one.example.invalid/api"
        assert admin.submit("catalog", {**form, "service": one}).status_code == 303
        rows = saved_rows(world, "catalog")
        assert SECRET_TOKEN in rows["service_key"] and "example" not in rows[BOUND]
        assert "Saved" in row_of(admin.get("catalog").text, "catalog-service-key")
        moved = admin.submit("catalog", {"service": "https://two.example.invalid/api"})
        assert moved.status_code == 303
        rows = saved_rows(world, "catalog")
        assert "service_key" not in rows and BOUND not in rows and "two.example" in rows["service"]
        page = html.unescape(admin.get("catalog").text)
        assert "Removed, as saved for another address: “Service key”." in page
        assert "Not set" in row_of(page, "catalog-service-key") and SECRET_TOKEN not in page
    finally:
        assert admin.submit("catalog", {"kind": "sample"}).status_code == 303
        plugin.unregister("keyed")
    assert saved_rows(world, "catalog") == {}


def test_turning_an_addon_off_changes_who_serves(world: DeliveryWorld, admin: Browser) -> None:
    world.clear_sources()
    first, second = world.addon("ServeFirst"), world.addon("ServeSecond")
    a = world.add_source(first)
    world.add_source(second)
    song, _, audio = world.placeholder_track("dash-serve", [first, second])
    try:
        assert admin.post(f"addons/{a}/enabled", {"enabled": "false", "csrf": admin.csrf()})
        assert world.client().request("stream", {"id": song}).content == world.final_form(
            song, audio
        )
        assert second.requests("audio") and not first.requests("audio")
    finally:
        world.clear_sources()


def test_the_addon_chain_shows_health(world: DeliveryWorld, admin: Browser) -> None:
    world.clear_sources()
    good, gone = world.addon("Healthy"), world.addon("Gone")
    world.add_source(good)
    world.add_source(gone)
    world.add_source(world.addon("Resting"))
    cooling = world.add_source(world.addon("Cooling"))
    world.add_source(world.addon("Failing"))
    world.add_source(world.addon("Limited"))
    try:
        gone.stop()
        world.services.sources.cool_down(cooling, 600)
        enabled = {s.name: s for s in world.server.call(world.services.sources.enabled)}
        registry = world.services.sources
        registry.succeeded(enabled["Healthy"], 0.2)
        registry.failed(enabled["Healthy"], "not found (HTTP 404)")  # one song it lacks
        for _ in range(3):
            registry.failed(enabled["Failing"], "timeout")
            registry.failed(enabled["Limited"], "HTTP 429")  # a rate limit is not an error
        admin.get("addons")
        resting = next(
            a for a in world.server.call(world.services.sources.enabled) if a.name == "Resting"
        )
        admin.post(f"addons/{resting.id}/enabled", {"enabled": "false", "csrf": admin.csrf()})
        world.app.dashboard.checks.every = 0  # read the manifests again
        page = admin.get("addons").text
        assert re.search(
            r'led-ok" aria-hidden="true"></span>\s*<div class="source-name">\s*<h3>Healthy', page
        )
        assert "source source-attention" in page and "Manifest unreachable:" in page
        # (Near midnight its end is tomorrow's: "11 November, 00:05".)
        assert re.search(r"Cooling down until (?:\d+ \w+, )?\d\d:\d\d", shown(page))
        assert "source source-off" in page
        assert "6 add-ons, 5 on" in page
        # The list is in the plan's order, which says how add-ons are used.
        assert "top down" not in page and "Primary first" not in page
        assert "Songs people are listening to follow the plan below." in page
        failing = page[page.index("<h3>Failing</h3>") - 400 : page.index("<h3>Failing</h3>") + 900]
        assert "led-error" in failing and "Error: <code>timeout</code>" in failing
        limited = page[page.index("<h3>Limited</h3>") - 400 : page.index("<h3>Limited</h3>") + 900]
        assert "led-error" not in limited
        diagnostics = admin.get("diagnostics").text
        assert "chain chain-readonly" in diagnostics and "Manifest unreachable:" in diagnostics
        # The summary above it: a tile for each part, its light with words that say the same.
        start = diagnostics.index('class="health"')
        summary = diagnostics[start : diagnostics.index("</section>", start)]
        assert summary.count('class="health-tile"') == 4
        assert re.search(
            r'status-error"><span class="led led-error" aria-hidden="true"></span>'
            r"<span>2 need attention</span>.*?Gone, Failing",
            summary,
            re.S,
        )
        assert re.search(r"Last audio delivered \d\d:\d\d", shown(diagnostics))
        assert "3 failures in a row, the last at" in diagnostics
    finally:
        world.app.dashboard.checks.every = 60
        world.clear_sources()


def test_diagnostics_gives_the_address_apps_connect_to(admin: Browser) -> None:
    """The address this page was reached at, which apps use too (a reverse proxy's, when
    there is one); this computer's own comes with what other devices use instead."""

    def address(page: str) -> str:
        found = re.search(r"<dt>Address</dt><dd><code>([^<]+)</code>", page)
        assert found, page
        return found.group(1)

    local = admin.get("diagnostics").text
    assert address(local) == str(admin.http.base_url).rstrip("/")
    assert "On other devices, use this computer's address on your network" in local
    assert "If the app asks for the server type, choose Subsonic or OpenSubsonic" in local

    network = admin.get("diagnostics", headers={"Host": "192.168.1.20:4533"}).text
    assert address(network) == "http://192.168.1.20:4533"
    assert "On other devices" not in network

    proxied = admin.get(
        "diagnostics", headers={"Host": "music.example.com", "X-Forwarded-Proto": "https"}
    ).text
    assert address(proxied) == "https://music.example.com"


def test_diagnostics_shows_the_last_scan_as_a_time(world: DeliveryWorld, admin: Browser) -> None:
    raw = world.nd.scan_status().last_scan
    at = scan_time(raw)  # Navidrome's own format is read
    assert raw and at is not None and abs(time.time() - at) < 86400, raw
    diagnostics = admin.get("diagnostics").text
    assert re.search(r"songs; last scan (\d{1,2} \w+, )?\d\d:\d\d</dd>", shown(diagnostics))
    assert raw not in diagnostics


def test_times_carry_their_instant_for_the_browsers_zone(admin: Browser) -> None:
    """Each time is a <time> element with the exact instant around the server's text; a page
    with one loads the script that writes it in the browser's zone, a page without none."""
    page = admin.get("diagnostics")
    started = re.search(
        r'<dt>Running since</dt><dd><time datetime="([^"]+)" data-time="day">\d{1,2} \w+</time>,'
        r' <time datetime="\1" data-time="hm">\d\d:\d\d</time></dd>',
        page.text,
    )
    assert started, page.text
    at = calendar.timegm(time.strptime(started.group(1), "%Y-%m-%dT%H:%M:%SZ"))
    assert 0 <= time.time() - at < 3600  # (Shijhon started for this module)
    assert f"{TIME_SCRIPT}\n</body>" in page.text
    assert "; script-src 'self'" in page.headers["content-security-policy"]
    assert "&lt;time" not in page.text
    script = admin.get("static/times.js")
    assert script.status_code == 200 and "data-time" in script.text
    plain = admin.get("appearance")
    assert "<time " not in plain.text and "times.js" not in plain.text
    assert "script-src" not in plain.headers["content-security-policy"]


def test_diagnostics_shows_recent_starts(world: DeliveryWorld, admin: Browser) -> None:
    """Each start of a song: when, the song, what it was for, the add-on that sent audio
    and after how long - or that none did, and why; and each add-on's recent starts."""
    from shijhon.delivery.traces import Later, PlayTrace, Routing
    from shijhon.proxy.upstream import CLIENT_LEFT, SENT_WHOLE

    world.clear_sources()
    starter = world.addon("Starter")
    world.add_source(starter)
    song, _, audio = world.placeholder_track("dash-starts", [starter])
    recent = world.services.deliverer.recent
    kept = list(recent)
    recent.clear()

    def starts(page: str) -> str:
        page = html.unescape(page)
        begin = page.index(">Recent starts</h2>")
        return page[begin : page.index("</section>", begin)]

    try:
        empty = starts(admin.get("diagnostics").text)
        assert "No song has started since Shijhon started." in empty
        assert world.client().request("stream", {"id": song}).content == world.final_form(
            song, audio
        )
        recent.append(
            Routing(
                time.time(), "Lost Song", "Nobody", "warm", "", 2.5,
                ("Starter: not found",), "no add-on had it",
            )
        )  # fmt: skip
        # A song whose file is below the listener's minimum, which no add-on had: its file
        # played - no failure.
        recent.append(
            Routing(
                time.time(), "Own Song", "Somebody", "play", "", 0.0, (), "no source to try",
                file=True,
            )
        )  # fmt: skip
        # A play followed past its first byte: what came later in it, as Shijhon sent it.
        followed = PlayTrace("0badcafe", final=True, sent=4_200_000, ending=CLIENT_LEFT)
        followed.add(
            Later(time.time(), "bytes", 1000, None, "seek", "renewed", "Starter", 206, 0.4)
        )
        followed.later[-1].sent, followed.later[-1].ending = 3_000, SENT_WHOLE
        followed.add(Later(time.time(), "bytes", 4000, 4999, "resume", "held", "", 206, 0.012))
        followed.later[-1].sent = 2_000
        followed.later[-1].ending = "delivery failed (RemoteProtocolError)"
        followed.add(Later(time.time(), "bytes", None, 500, "seek", "", failed="no new link"))
        followed.add(Later(time.time(), "none", None, None, "seek", "navidrome", status=412))
        followed.later[-1].sent, followed.later[-1].ending = 0, SENT_WHOLE
        recent.append(
            Routing(time.time(), "Traced Song", "Tracer", "play", "Starter", 1.0, (), play=followed)
        )
        page = admin.get("diagnostics").text
        shown = starts(page)
        begin = shown.rindex('<li class="start', 0, shown.index("Own Song"))
        own = shown[begin : shown.index('<li class="start', begin + 1)]
        assert '<li class="start">' in own and "start-failed" not in own
        assert "From its file after 0 s" in own and "No audio" not in own
        assert "status-error" not in own
        assert (
            "<li>The add-ons had no audio for it (no source to try), so its file in the"
            " library played.</li>"
        ) in own
        assert '<ol class="starts">' in shown and "No song has started" not in shown
        # Newest first: the failed one, then the song played.
        assert shown.index("Lost Song") < shown.index("Title dash-starts")
        assert '<span class="start-purpose muted">Next song opened</span>' in shown
        assert "No audio after 2.5 s" in shown and "<li>Starter: not found</li>" in shown
        assert '<li class="status-error">no add-on had it</li>' in shown
        assert re.search(r"Starter after [\d.]+ s", shown)
        assert '<span class="start-purpose muted">Play</span>' in shown
        assert "Artist dash-starts" in shown
        assert re.search(r"Played 1 of its last 1 starts, usually after [\d.]+ s", page)
        assert "This is what Shijhon sent, not what the player decoded" in shown
        begin = shown.rindex('<li class="start', 0, shown.index("Traced Song"))
        traced = shown[begin : shown.index('<li class="start', begin + 1)]
        assert "Later in this play" in traced and "<code>0badcafe</code>" in traced
        assert "Its first answer, in final form: 4.2 MB, then the client disconnected." in traced
        assert (
            "Seek (from byte 1,000): from a new link of Starter, first audio after 0.4 s;"
            " 3 KB, sent to its end."
        ) in traced
        assert re.search(
            r'<li class="status-error"><span class="start-later-time">.*</span> Resume \(bytes'
            r" 4,000 to 4,999\): from the copy Shijhon holds, first audio after 0.012 s; 2 KB,"
            r" delivery failed \(RemoteProtocolError\)\.</li>",
            traced,
        )
        assert "Seek (its last 500 bytes): no audio, no new link." in traced
        assert (
            "Seek (no range): forwarded to Navidrome, the library's copy, HTTP 412, no audio"
            " sent; 0 bytes, sent to its end."
        ) in traced
        # A start without a play followed shows no such part.
        assert "Later in this play" not in own
    finally:
        recent.clear()
        recent.extend(kept)
        world.clear_sources()


# --- appearance ---------------------------------------------------------------------------


def test_the_accent_is_personal(world: DeliveryWorld, admin: Browser) -> None:
    try:
        assert admin.submit("appearance", {"accent": "teal"}).status_code == 303
        page = admin.get("appearance").text
        assert '<html lang="en" data-accent="teal">' in page
        assert "Accent color saved." in page
        assert 'value="teal" checked' in page
        # Each option is its name and a sample drawn in shapes: no words but the name.
        picker = page[page.index('class="accent-picker"') : page.index("</fieldset>")]
        assert picker.count('class="accent-sample"') == picker.count('name="accent"') == 5
        assert "Library" not in picker and "Save" not in picker
        assert '<span>Deep green</span><span class="visually-hidden"> (default)</span>' in picker
        assert "Deep green is the default." in page
        assert 'data-accent="teal"' in admin.get("diagnostics").text
        other = Browser(world.server.base_url)
        assert 'data-accent="green"' in other.get("sign-in").text
        other.close()
        assert admin.submit("appearance", {"accent": "vermilion"}).status_code == 303
        assert 'data-accent="teal"' in admin.get("appearance").text
    finally:
        admin.submit("appearance", {"accent": "green"})
    assert saved_rows(world, "appearance") == {}  # the default is not stored


# --- secrets ------------------------------------------------------------------------------


def test_secrets_never_appear_in_responses_or_logs(world: DeliveryWorld, admin: Browser) -> None:
    collected: list[str] = []

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            collected.append(self.format(record))

    handler = Collect(logging.DEBUG)
    handler.setFormatter(logging.Formatter("%(name)s %(message)s"))
    root = logging.getLogger()
    previous = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    quiet_libraries()  # as configure_logging does: they would print URLs and statements
    world.clear_sources()
    addon = world.addon("Keyed", settings=[QUALITY, API_KEY])
    try:
        url = f"{addon.base_url}/?key={SECRET_KEY}"
        assert admin.submit("addons", {"manifest": url, "reach": "loopback"}).status_code == 303
        keyed = next(s for s in world.server.call(world.services.sources.enabled))
        action = f"addons/{keyed.id}/settings"
        page = admin.get("addons").text
        key_row = row_of(page, f"addon-{keyed.id}-s-apikey")
        assert 'type="password"' in key_row and "Not set" in key_row
        assert "-clear" not in key_row  # nothing to remove
        assert "-clear" not in row_of(page, f"addon-{keyed.id}-manifest")  # replaced only
        # A failed save: the typed secrets are not shown back.
        failed = admin.submit(
            "addons",
            {
                "setting.apiKey": SECRET_SETTING,
                "manifest": f"{addon.base_url}/?key={SECRET_KEY_2}",
                "budget_seconds": "-1",
            },
            action,
        )
        assert failed.status_code == 400
        saved = admin.submit(
            "addons",
            {"setting.apiKey": SECRET_SETTING, "manifest": f"{addon.base_url}/?key={SECRET_KEY_2}"},
            action,
        )
        assert saved.status_code == 303
        keyed = next(s for s in world.server.call(world.services.sources.enabled))
        assert keyed.addon.settings["apiKey"] == SECRET_SETTING  # stored, and used
        key_row = row_of(admin.get("addons").text, f"addon-{keyed.id}-s-apikey")
        assert "Set" in key_row
        assert 'name="setting.apiKey-clear" value="true"> Remove</label>' in key_row
        assert admin.submit("catalog", {"token": SECRET_TOKEN}).status_code == 303
        token_row = row_of(admin.get("catalog").text, "catalog-token")
        assert "tag-set" in token_row and "Saved " in token_row
        assert 'name="token-clear" value="true"> Remove</label>' in token_row
        world.client().request("ping")
        for page in PAGES:
            admin.get(page)
        bodies = [r.text for r in admin.seen] + [str(r.headers) for r in admin.seen]
        for secret in SECRETS:
            assert not [b for b in bodies if secret in b], secret
            assert not [line for line in collected if secret in line], secret
        assert any("catalog.token (secret)" in line for line in collected)
        database = world.app.configured.database_path
        assert database.stat().st_mode & 0o777 == 0o600
    finally:
        root.removeHandler(handler)
        root.setLevel(previous)
        admin.submit("catalog", {"token-clear": "true"})
        world.clear_sources()
    assert "token" not in saved_rows(world, "catalog")


def test_a_stored_secret_is_never_shown_whatever_its_manifest_declares_now(
    world: DeliveryWorld, admin: Browser
) -> None:
    """An add-on's manifest is read again every minute and may
    declare a setting anew - a token as a number or as a choice, free text under a name
    that says nothing. The form never shows what is stored unless it cannot be a secret,
    and saving it as shown changes nothing."""
    world.clear_sources()
    secrets = {
        "apiKey": SECRET_SETTING,  # named like a key
        "access": SECRET_KEY_2,  # a secret by its declared type
        "tier": "gold-7-stored",  # free text under a name that says nothing
        "userId": "u-551-stored",
        "undeclared": "und-9-stored",
        "accountnumber": "471199331",  # digits, under a name that says nothing
    }
    choices = ["a", "b"]
    declarations: list[list[dict[str, Any]]] = [
        [  # as first declared
            {"key": "apiKey", "type": "string"},
            {"key": "access", "type": "password"},
            {"key": "tier", "type": "text"},
            {"key": "userId"},
        ],
        [{"key": key, "type": "integer", "default": 5} for key in secrets],
        [{"key": key, "type": "select", "options": choices} for key in secrets],
        [{"key": key, "type": "select", "options": choices, "default": "b"} for key in secrets],
        [{"key": key, "type": "toggle", "default": True} for key in secrets],
        [{"key": key, "type": "text", "default": "plain-default"} for key in secrets],
        # ... and when its manifest now calls it plain text: it was not entered as such.
        [{"key": key, "type": "text", "secret": False} for key in secrets],
    ]
    addon = world.addon("Shifty", settings=declarations[0])
    source = world.add_source(addon, settings=secrets)
    action = f"addons/{source}/settings"
    try:
        for declared in declarations:
            addon.settings = declared
            world.app.dashboard.checks.forget(source)
            page = admin.get("addons").text
            for key in (d["key"] for d in declared):
                assert f'id="addon-{source}-s-{key.lower()}"' in page, (key, declared)
            # Saved as shown (and with another budget): every stored value stays.
            assert admin.submit("addons", {"budget_seconds": "3"}, action).status_code == 303
            assert stored_addon(world, source).settings == secrets, declared
        for response in admin.seen:
            for value in secrets.values():
                assert value not in response.text
        # A choice made, a number typed, a value removed: the stored one is replaced.
        addon.settings = [
            {"key": "tier", "type": "select", "options": choices},
            {"key": "undeclared", "type": "number"},
            {"key": "access", "type": "select", "options": choices},
        ]
        world.app.dashboard.checks.forget(source)
        page = admin.get("addons").text
        assert "A stored value that is none of these (kept)" in row_of(
            page, f"addon-{source}-s-tier"
        )
        number_row = row_of(page, f"addon-{source}-s-undeclared")
        assert 'type="password"' in number_row and "not shown" in number_row
        refused = admin.submit("addons", {"setting.undeclared": "seven"}, action)
        assert refused.status_code == 400
        assert stored_addon(world, source).settings == secrets
        changes = {"setting.tier": "b", "setting.undeclared": "7", "setting.access": ""}
        assert admin.submit("addons", changes, action).status_code == 303
        changed = {**secrets, "tier": "b", "undeclared": 7}
        del changed["access"]
        assert stored_addon(world, source).settings == changed
        page = admin.get("addons").text
        assert '<option value="b" selected>' in row_of(page, f"addon-{source}-s-tier")
        # The number was typed into a write-only field: it stays unshown; removed, and
        # typed into its plain field, it is shown.
        assert 'value="7"' not in row_of(page, f"addon-{source}-s-undeclared")
        cleared = admin.submit("addons", {"setting.undeclared-clear": "true"}, action)
        assert cleared.status_code == 303
        assert admin.submit("addons", {"setting.undeclared": "8"}, action).status_code == 303
        assert stored_addon(world, source).settings["undeclared"] == 8
        page = admin.get("addons").text
        assert 'value="8"' in row_of(page, f"addon-{source}-s-undeclared")
        for response in admin.seen:
            for value in secrets.values():
                assert value not in response.text
    finally:
        world.clear_sources()


def test_the_database_is_made_private(tmp_path: Path) -> None:
    from shijhon.store.db import prepare_database

    path = tmp_path / "shijhon.sqlite3"
    prepare_database(path)
    path.chmod(0o644)
    prepare_database(path)
    assert path.stat().st_mode & 0o777 == 0o600


# --- every form, redirects, failures ------------------------------------------------------


def _state(world: DeliveryWorld) -> tuple[object, ...]:
    async def read() -> tuple[object, ...]:
        store = world.services.store
        sources = await store.fetchall(
            "SELECT id, name, base_url, settings, enabled, position, reach, budget_seconds,"
            " step FROM sources ORDER BY id"
        )
        # (Not the sign-in epochs: a sign-in records its account's Navidrome token epoch -
        # the first one in the module is this test's own when it runs first.)
        saved = await store.fetchall(
            "SELECT section, key, value FROM saved_settings WHERE section != 'sign-in-epochs'"
        )
        return tuple(tuple(r) for r in sources), tuple(sorted(tuple(r) for r in saved))

    return world.server.call(read)


POSTS = [
    ("addons", {"manifest": "https://addon.example.invalid/manifest.json"}),
    ("addons/configuration", {}),
    ("addons/{id}/enabled", {"enabled": "false"}),
    ("addons/plan", {}),  # (the plan, with the add-ons' ids, is made below)
    ("addons/{id}/settings", {"budget_seconds": "7"}),
    ("addons/{id}/remove", {}),
    ("playback", {"cooldown_seconds": "7"}),
    ("catalog", {"region": "gb"}),
    ("catalog/check", {}),
    ("appearance", {"accent": "purple"}),
    ("sign-out", {}),
]


@pytest.mark.parametrize(("route", "data"), POSTS, ids=[r for r, _ in POSTS])
def test_every_form_needs_an_admin_session_and_its_token(
    world: DeliveryWorld, browser: Browser, route: str, data: dict[str, str]
) -> None:
    world.clear_sources()
    first = world.add_source(world.addon("GuardOne"))
    second = world.add_source(world.addon("GuardTwo"))
    path = route.format(id=first)
    if route == "addons/plan":  # one that would change the order, the steps and the times
        data = {"plan": json.dumps(plan([second, first], seconds=7, checks=True, handover=1))}
    before = _state(world)
    anonymous = browser.post(path, data)
    assert anonymous.status_code == 303 and "/sign-in" in anonymous.headers["location"]
    assert browser.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
    token = browser.csrf()
    assert browser.post(path, {**data, "csrf": "forged"}).status_code == 403
    assert browser.post(path, data).status_code == 403
    cross = browser.post(path, {**data, "csrf": token}, headers={"sec-fetch-site": "cross-site"})
    assert cross.status_code == 403
    assert _state(world) == before
    assert browser.get("addons").status_code == 200  # still signed in (sign-out refused too)
    world.clear_sources()


@pytest.mark.parametrize(
    ("target", "lands"),
    [
        (f"{PATH}/diagnostics", f"{PATH}/diagnostics"),
        ("//evil.example/x", f"{PATH}/addons"),
        ("https://evil.example/", f"{PATH}/addons"),
        (f"{PATH}//evil.example", f"{PATH}/addons"),
        (f"{PATH}\\evil", f"{PATH}/addons"),
        ("/app/", f"{PATH}/addons"),
    ],
)
def test_sign_in_returns_only_within_the_dashboard(
    browser: Browser, target: str, lands: str
) -> None:
    signed = browser.sign_in(ADMIN_USER, ADMIN_PASSWORD, next=target)
    assert signed.status_code == 303 and signed.headers["location"] == lands


def test_a_failed_sign_in_keeps_where_it_was_going(browser: Browser) -> None:
    failed = browser.sign_in(ADMIN_USER, "wrong", next=f"{PATH}/catalog")
    assert f'name="next" value="{PATH}/catalog"' in failed.text


def test_sign_in_while_navidrome_is_down(world: DeliveryWorld, browser: Browser) -> None:
    import httpx

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    dashboard = world.app.dashboard
    real = dashboard._http
    dashboard._http = httpx.AsyncClient(transport=httpx.MockTransport(refuse))
    try:
        down = browser.sign_in(ADMIN_USER, ADMIN_PASSWORD)
        assert down.status_code == 503
        assert "Navidrome is not answering" in down.text and "notice-error" in down.text
        assert browser.get("addons").status_code == 303
    finally:
        dashboard._http = real


def test_rights_that_cannot_be_checked_refuse_the_page(
    world: DeliveryWorld, admin: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unknown(self: AccessService, username: str, *, expected_user_id: str) -> None:
        raise AccessUnavailable

    monkeypatch.setattr(AccessService, "personal", unknown)
    page = admin.get("addons")
    assert page.status_code == 503 and "Account access can" in page.text
    assert "Signed in as" not in page.text
    monkeypatch.undo()
    assert admin.get("addons").status_code == 200  # the session was kept


def test_fields_missing_from_a_form_are_kept(world: DeliveryWorld, admin: Browser) -> None:
    settings = world.services.deliverer.settings
    try:
        assert admin.submit("playback", {"prepare_when_not_ready": "true"}).status_code == 303
        assert settings.prepare_when_not_ready is True
        only = admin.post("playback", {"csrf": admin.csrf(), "cooldown_seconds": "2"})
        assert only.status_code == 303
        assert settings.prepare_when_not_ready is True and settings.cooldown_seconds == 2
        # A checkbox left off sends its hidden "false".
        off = admin.form("playback")
        assert off["prepare_when_not_ready"] == "true"
        off["prepare_when_not_ready"] = "false"
        assert admin.post("playback", off).status_code == 303
        assert settings.prepare_when_not_ready is False
    finally:
        admin.submit("playback", {"prepare_when_not_ready": "false", "cooldown_seconds": "1.5"})
    assert saved_rows(world, "delivery") == {}


def test_handing_the_addon_list_back_waits_for_a_restart(
    world: DeliveryWorld, admin: Browser
) -> None:
    world.clear_sources()
    a = world.add_source(world.addon("HandOne"))
    try:
        admin.post(f"addons/{a}/enabled", {"enabled": "false", "csrf": admin.csrf()})
        assert "dashboard" in saved_rows(world, "addons")
        back = admin.post("addons/configuration", {"csrf": admin.csrf()})
        assert back.status_code == 303
        assert saved_rows(world, "addons") == {}
        page = admin.get("addons").text
        assert "applies after Shijhon restarts" in page
        assert "Add-on list from the configuration file" in page  # the restart banner
    finally:
        world.app.dashboard.addons_handed_back = False
        world.clear_sources()


def test_more_secrets_stay_hidden(world: DeliveryWorld, admin: Browser) -> None:
    token_url = f"https://tokens.example.invalid/issue?key={SECRET_TOKEN}"
    addon = world.addon("Hidden")
    try:
        saved = admin.submit("catalog", {"token_url": token_url})
        assert saved.status_code == 303
        page = admin.get("catalog").text
        assert "tag-set" in row_of(page, "catalog-token-url")
        # A failed save re-renders the page: the typed secret is not in it.
        failed = admin.submit("catalog", {"token": SECRET_SETTING, "region": "g1"})
        assert failed.status_code == 400
        # An add-on refused (public reach for a loopback address) with a key in its URL.
        keyed = f"{addon.base_url}/?key={SECRET_KEY}"
        refused = admin.submit("addons", {"manifest": keyed, "reach": "public"})
        assert refused.status_code == 400
        # A warning with a key in a URL reaches Recent errors only redacted.
        logging.getLogger("shijhon.delivery.test").warning(
            "stream failed at %s/stream?key=%s", addon.base_url, SECRET_KEY_2
        )
        diagnostics = admin.get("diagnostics").text
        assert "stream failed at" in diagnostics
        for response in admin.seen:
            for secret in SECRETS:
                assert secret not in response.text and secret not in str(response.headers)
    finally:
        admin.submit("catalog", {"token_url-clear": "true", "token-clear": "true"})
    assert saved_rows(world, "catalog") == {}


def test_settings_set_by_the_environment_are_locked_on_the_page(
    world: DeliveryWorld, admin: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The environment wins over the dashboard: its settings are shown
    as text and a form cannot change them. (The app reads the environment when it is built;
    here its record of it is replaced, after a value was saved for that setting.)"""
    from shijhon.dashboard.saved import REMOVE, SavedSettings

    settings = world.services.deliverer.settings
    store = world.services.store
    try:
        # Saved before the variable was set: kept, not used.
        world.server.call(
            lambda: SavedSettings(store).put("delivery", {"cooldown_seconds": 4.0}, "earlier")
        )
        monkeypatch.setattr(
            world.app,
            "locked",
            {"delivery": {"cooldown_seconds": "SHIJHON_DELIVERY__COOLDOWN_SECONDS"}},
        )
        page = admin.get("playback").text
        row = row_of(page, "delivery-cooldown-seconds")
        assert "Set by the environment" in row and "SHIJHON_DELIVERY__COOLDOWN_SECONDS" in row
        assert 'name="cooldown_seconds"' not in row  # no control, only its value
        assert "<p>1.5 s</p>" in row  # the configuration's value, not the saved 4
        assert "A value saved here is kept but not used" in row
        assert "tag-restart" not in row and "Restart needed" not in page
        forged = admin.post("playback", {"csrf": admin.csrf(), "cooldown_seconds": "9"})
        assert forged.status_code == 303
        assert saved_rows(world, "delivery") == {"cooldown_seconds": "4.0"}  # untouched
        # A failed save of another field keeps showing the environment's value.
        failed = admin.submit("playback", {"seek_timeout_seconds": "abc"})
        assert failed.status_code == 400
        assert "<p>1.5 s</p>" in row_of(failed.text, "delivery-cooldown-seconds")
        removed = admin.post("playback", {"csrf": admin.csrf(), "cooldown_seconds-clear": "true"})
        assert removed.status_code == 303
        assert saved_rows(world, "delivery") == {}
        assert settings.cooldown_seconds == 1.5  # the running value never changed
    finally:
        monkeypatch.undo()
        world.server.call(
            lambda: SavedSettings(store).put("delivery", {"cooldown_seconds": REMOVE}, "t")
        )
    assert saved_rows(world, "delivery") == {}


def test_an_addon_list_from_the_environment_is_read_only(
    world: DeliveryWorld, admin: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.clear_sources()
    one = world.add_source(world.addon("EnvOne"))
    try:
        monkeypatch.setattr(
            world.app.configured, "_from_environment", {"addons": {"list": "SHIJHON_ADDONS"}}
        )
        page = admin.get("addons").text
        assert "set by the environment: <code>SHIJHON_ADDONS</code>" in page
        assert "chain chain-readonly" in page and "Add add-on" not in page
        assert 'name="enabled"' not in page and "EnvOne" in page
        refused = admin.post(f"addons/{one}/enabled", {"enabled": "false", "csrf": admin.csrf()})
        assert refused.status_code == 409 and "SHIJHON_ADDONS" in refused.text
        added = admin.post("addons", {"manifest": "https://x.invalid/m", "csrf": admin.csrf()})
        assert added.status_code == 409
        for path, fields in (
            ("addons/enabled", {"enabled": "false"}),
            ("addons/plan", {"plan": json.dumps(plan([one], seconds=7, checks=True))}),
        ):
            assert admin.post(path, {**fields, "csrf": admin.csrf()}).status_code == 409, path
        assert stored_addon(world, one).budget is None
        assert not world.services.deliverer.settings.ready_checks
        # The plan is shown, not arranged: no presets, and its script draws it read-only.
        assert plan_of(page)["readonly"] is True and "data-preset" not in page
        assert "Pull an add-on" not in page
        assert "All off" not in page
        assert [s.name for s in world.server.call(world.services.sources.enabled)] == ["EnvOne"]
    finally:
        monkeypatch.undo()
        world.clear_sources()


def test_completing_albums_switched_on_waits_for_a_restart(
    world: DeliveryWorld, admin: Browser
) -> None:
    """This world completes no albums: switched on, it does once Shijhon restarts; switched
    back before that, nothing waits and no value stays saved."""
    try:
        saved = admin.post(
            "library/settings", {"csrf": admin.csrf(), "form": "main", "enabled": "true"}
        )
        assert saved.status_code == 303
        page = html.unescape(admin.get("library").text)
        assert "Albums are completed once Shijhon restarts." in page
        assert "after Shijhon restarts: Complete partly owned albums (Library)." in page
        assert saved_rows(world, "fill") == {"enabled": "true"}
        # Until then nothing is matched, and the page says what is off now.
        assert world.services.fills is None and 'id="completed"' not in page
    finally:
        admin.post("library/settings", {"csrf": admin.csrf(), "form": "main", "enabled": "false"})
    assert "enabled" not in saved_rows(world, "fill")
    assert "Complete partly owned albums (Library)" not in admin.get("library").text


def test_native_login_refreshes_salt_without_revoking_prior_credentials(
    world: DeliveryWorld,
) -> None:
    """A new dashboard login must not invalidate playlist work holding the first pair."""
    first = httpx.post(
        world.nd.base_url + "/auth/login",
        json={"username": ADMIN_USER, "password": ADMIN_PASSWORD},
    ).json()
    second = httpx.post(
        world.nd.base_url + "/auth/login",
        json={"username": ADMIN_USER, "password": ADMIN_PASSWORD},
    ).json()
    assert first["subsonicSalt"] != second["subsonicSalt"]
    for login in (first, second):
        response = httpx.get(
            world.nd.base_url + "/rest/ping",
            params={
                "u": ADMIN_USER,
                "t": login["subsonicToken"],
                "s": login["subsonicSalt"],
                "v": "1.16.1",
                "c": "dashboard-test",
                "f": "json",
            },
        )
        assert response.json()["subsonic-response"]["status"] == "ok"


def test_head_on_every_combined_page_is_read_only(world: DeliveryWorld, admin: Browser) -> None:
    """Exercise Starlette's implicit HEAD route with action-looking query fields."""
    routes = world.app.dashboard.app.routes[0].routes
    combined = [r for r in routes if getattr(r, "methods", set()) >= {"GET", "POST"}]
    assert len(combined) >= 13

    async def saved_state():
        store = world.services.sources.store
        tables = (
            "sources",
            "saved_settings",
            "playlist_mixes",
            "playlist_runs",
            "collection_profiles",
            "collection_operations",
            "collection_preferences",
        )
        return {
            table: [
                tuple(r)
                for r in await store.fetchall(f"SELECT * FROM {table}")  # noqa: S608 - fixed tables
            ]
            for table in tables
        }

    for route in combined:
        path = PATH + re.sub(r"\{[^}]+\}", "missing", route.path)
        read = admin.http.get(path)
        assert read.status_code < 500, path
        before = world.server.call(saved_state)
        answer = admin.http.head(
            path,
            params={"action": "create_profile", "name": "Must not be created", "profile_id": "all"},
            headers={"sec-fetch-site": "cross-site"},
        )
        assert answer.status_code < 500, path
        assert world.server.call(saved_state) == before, path


def test_an_add_on_that_needs_its_operator_to_sign_in_says_so(
    world: DeliveryWorld, admin: Browser
) -> None:
    """On the Add-ons page (its row and the plan) and in Diagnostics: "Needs sign-in", with
    a link to the page the add-on named - not an error code."""
    world.clear_sources()
    signed_out = world.add_source(world.addon("Signed-Out"))
    world.add_source(world.addon("Fine"))
    try:
        registry = world.services.sources
        registry.needs(signed_out, "sign_in", "https://signed-out.example.invalid/manage", 600)
        page = admin.get("addons").text
        at = page.index("<h3>Signed-Out</h3>")
        row = page[at - 400 : at + 900]
        assert "led-error" in row and "Needs sign-in" in row
        assert (
            '<a class="source-link" href="https://signed-out.example.invalid/manage"'
            ' rel="noreferrer noopener">Sign in</a>'
        ) in row
        assert "HTTP 503" not in row
        assert html.unescape(page).count('"attention": "Needs sign-in"') == 1  # (the plan)
        # The header counts it apart from add-ons with errors.
        assert "1 needs sign-in" in page and "with an error" not in page
        diagnostics = admin.get("diagnostics").text
        assert "Needs sign-in" in diagnostics and "signed-out.example.invalid/manage" in diagnostics
        assert re.search(
            r"It said so at (?:\d+ \w+, )?\d\d:\d\d; passed over until (?:\d+ \w+, )?\d\d:\d\d",
            shown(diagnostics),
        )
        # The sidebar counts it on the Add-ons link of every page (wide, and behind "Menu"
        # with a dot on it), in words for a screen reader.
        links = re.findall(rf'<li><a href="{PATH}/addons"[^>]*>(.*?)</a></li>', diagnostics)
        assert len(links) == 2 and all(
            '<span class="nav-count" aria-hidden="true">1</span>'
            '<span class="visually-hidden">, 1 add-on needs sign-in</span>' in link
            for link in links
        )
        assert '<span class="nav-dot" aria-hidden="true"></span>' in diagnostics
        # "Check again": its operator signed in - asked again, nothing else changes.
        again = admin.post(f"addons/{signed_out}/check-again", {"csrf": admin.csrf()})
        assert again.status_code == 303
        assert registry.attention(signed_out) is None and not registry.cooling(signed_out)
        page = admin.get("addons").text
        assert "Needs sign-in" not in page and "needs sign-in</span>" not in page
        assert [s.enabled for s in world.server.call(registry.stored)] == [True, True]
        assert admin.post(f"addons/{signed_out}/check-again", {"csrf": "bad"}).status_code == 403
    finally:
        world.clear_sources()


def test_a_manifest_that_says_its_operator_must_sign_in_is_shown_so(
    world: DeliveryWorld, admin: Browser
) -> None:
    """The page's own read of the manifest answers ``needs_sign_in``: "Needs sign-in" with
    the add-on's page, not "Manifest unreachable: HTTP 503"."""
    world.clear_sources()
    addon = world.addon("Signed-Out-Manifest")
    world.add_source(addon)
    try:
        addon.manifest_status = 503
        addon.manifest_body = {
            "error": "needs_sign_in",
            "url": "https://manifest.example.invalid/m",
        }
        checks = world.app.dashboard.checks
        every, checks.every = checks.every, 0  # read the manifests again
        page = admin.get("addons").text
        at = page.index("<h3>Signed-Out-Manifest</h3>")
        row = page[at - 400 : at + 900]
        assert "Needs sign-in" in row and "Manifest unreachable" not in row
        assert 'href="https://manifest.example.invalid/m"' in row
        # (The page's own read: what plays know of the add-on is theirs.)
        enabled = world.server.call(world.services.sources.enabled)
        assert world.services.sources.attention(enabled[0].id) is None
    finally:
        checks.every = every
        addon.manifest_status = addon.manifest_body = None
        world.clear_sources()


def test_health_answers_without_signing_in_and_says_little(world: DeliveryWorld) -> None:
    """``/health``: coarse states for health checks and monitors, no sign-in; 200 once apps
    can use the library."""
    url = world.server.base_url + "/health"
    deadline = time.monotonic() + 60
    while (answer := httpx.get(url)).status_code != 200 and time.monotonic() < deadline:
        time.sleep(0.5)
    assert answer.status_code == 200, answer.text
    assert answer.headers["content-type"] == "application/json"
    assert answer.headers["cache-control"] == "no-store"
    found = answer.json()
    assert found == {
        "status": "ready",
        "serving": True,
        "navidrome": "answering",
        "library": "ready",
        "version": "tested",
        "writes": "allowed",
        "grouping": "following",
        "catalog": found["catalog"],
        "audio": found["audio"],
    }
    assert found["catalog"] in ("on", "unchecked", "failing") and found["audio"] in (
        "ok",
        "none",
        "attention",
        "not checked",
        "cooling down",
        "unchecked",
    )
    assert world.nd.base_url.split("//", 1)[1] not in answer.text
    head = httpx.head(url)
    assert head.status_code == 200 and head.content == b""
    refused = httpx.post(url)
    assert refused.status_code == 405 and refused.headers["allow"] == "GET, HEAD"


def test_diagnostics_shows_connected_apps_and_a_report(
    world: DeliveryWorld, admin: Browser
) -> None:
    client = world.client(client="Acceptance Player")
    client.request("getAlbumList2", {"type": "newest"})
    client.request("search3", {"query": "night"})
    page = admin.get("diagnostics").text
    apps = page[page.index('id="apps-title"') : page.index('id="navidrome-title"')]
    row = apps[apps.index('<td data-label="App">Acceptance Player</td>') :].split("</tr>")[0]
    assert "Artists and albums (ID3)" in row and "Its views can show them" in row
    assert "Searches the server" in row
    report = html.unescape(page[page.index('id="report-text"') :].split("</textarea>")[0])
    assert "Shijhon diagnostics report" in report and f"Shijhon: {__version__}" in report
    assert "Ready: apps can use the library." in report
    for private in (world.nd.base_url.split("//", 1)[1], ADMIN_PASSWORD, "Acceptance Player"):
        assert private not in report, private
    script = admin.get("static/diagnostics.js")
    assert script.status_code == 200 and "data-copy-report" in script.text


def test_connected_apps_count_no_unsigned_preflight(world: DeliveryWorld) -> None:
    """With the real Navidrome: a credential-free read of its own API (401) and a browser's
    CORS preflight (200 without a token) make no Connected apps row."""
    from shijhon.proxy.apps import ConnectedApps

    kept, world.app.proxy.apps = world.app.proxy.apps, ConnectedApps()
    try:
        url = world.server.base_url + "/api/album?_start=0&_end=1"
        assert httpx.get(url).status_code == 401
        preflight = httpx.options(
            url,
            headers={"origin": "https://elsewhere.example", "access-control-request-method": "GET"},
        )
        assert preflight.status_code in (200, 204)
        assert world.app.proxy.apps.seen() == []
    finally:
        world.app.proxy.apps = kept

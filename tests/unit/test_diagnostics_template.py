"""The Diagnostics page's template: the address apps connect to with how to add it, and a
link from each off or problem state to the page that fixes it."""

from __future__ import annotations

import re
import time
from types import SimpleNamespace
from typing import Any

import pytest
from jinja2 import Environment, PackageLoader, StrictUndefined

from shijhon.dashboard import status
from shijhon.dashboard.fields import format_number
from shijhon.dashboard.times import day, hm, when

NOW = time.time()


@pytest.fixture
def render():
    env = Environment(
        loader=PackageLoader("shijhon.dashboard", "templates"),
        autoescape=True,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters.update(
        hm=hm, day=day, when=when, number=format_number, count=lambda n: f"{n:,}",
        size=status.size_text,
    )  # fmt: skip

    def page(**changes: Any) -> str:
        context = dict(
            prefix="/shijhon",
            accent="green",
            user="admin",
            csrf="synthetic",
            current="diagnostics",
            nav=[],
            pending=[],
            can_restart=False,
            version="test",
            copyright="2026",
            license="AGPL-3.0",
            source_url="https://example.invalid",
            checked_at=NOW,
            apps_address="http://192.168.1.20:4533",
            apps_address_local=False,
            nd={"answering": True, "took_ms": 3, "version": "", "songs": None},
            nd_url="http://navidrome:4533",
            pinned="0.0.0",
            chain=[],
            catalog=catalog(check={"ok": True, "at": NOW, "took_ms": 5}),
            catalog_label="Add-on catalog",
            catalog_addon="",
            catalog_region="",
            schema=1,
            bundled=1,
            started=NOW,
            storage=None,
            library_read_only=False,
            database_private=True,
            errors=[],
            starts=[],
            backups={"last": None},
            readiness={},
            report="",
            apps=[],
            folders_show_catalog=False,
        )  # fmt: skip
        if "catalog" in changes:
            changes["catalog"] = catalog(**changes["catalog"])
        return env.get_template("diagnostics.html").render(**{**context, **changes})

    return page


def catalog(**given: Any) -> dict[str, Any]:
    """The catalog's state as the view gives it, every key present."""
    return {"kind": "addon", "running": True, "problem": None, "resting": None, "check": None,
            **given}  # fmt: skip


def tile(html: str, name: str) -> str:
    start = html.index(f">{name}</a>")
    return html[start : html.index("</li>", start)]


def addon(name: str, *, enabled: bool = True, light: str = "ok", attention: bool = False):
    return {
        "addon": SimpleNamespace(name=name, enabled=enabled),
        "order": 1,
        "health": {"light": light, "attention": attention, "words": "", "code": "",
                   "link": "", "detail": ""},
        "version": "",
        "starts": {"tried": 0},
    }  # fmt: skip


def test_the_address_apps_connect_to_and_how_to_add_it(render) -> None:
    html = render()
    connect = html[html.index('id="connect-title"') : html.index('id="navidrome-title"')]
    assert "<code>http://192.168.1.20:4533</code>" in connect
    assert (
        "If the app asks for the server type, choose Subsonic or OpenSubsonic, not Navidrome"
        in connect
    )
    assert "works only on this computer" not in connect
    # It comes right after the summary, before the parts in detail.
    assert html.index('class="health"') < html.index('id="connect-title"')


def test_this_computers_own_address_says_what_other_devices_use(render) -> None:
    html = render(apps_address="http://127.0.0.1:4533", apps_address_local=True)
    assert "<code>http://127.0.0.1:4533</code>" in html
    assert "On other devices, use this computer's address on your network in its place." in html


@pytest.mark.parametrize(
    ("chain", "words", "link"),
    [
        ([], "None added", "Add one on Add-ons"),
        ([addon("Off one", enabled=False)], "All off", "Turn one on in Add-ons"),
        (
            [addon("Broken", light="error", attention=True)],
            "1 needs attention",
            "Check it on Add-ons",
        ),
        (
            [addon("A", light="error", attention=True), addon("B", light="error", attention=True)],
            "2 need attention",
            "Check them on Add-ons",
        ),
        ([addon("Resting", light="cool")], "1 cooling down", "See it on Add-ons"),
    ],
)
def test_each_add_on_problem_links_to_add_ons(render, chain, words, link) -> None:
    found = tile(render(chain=chain), "Add-ons")
    assert f"<span>{words}</span>" in found
    assert f'<a class="health-link" href="/shijhon/addons">{link}</a>' in found


def test_working_add_ons_and_catalog_have_no_link(render) -> None:
    html = render(chain=[addon("Fine")])
    assert "health-link" not in tile(html, "Add-ons")
    assert "health-link" not in tile(html, "Catalog")


@pytest.mark.parametrize(
    ("catalog", "words", "href", "link"),
    [
        ({"kind": "none", "running": False}, "Off", "/shijhon/catalog", "Choose one on Catalog"),
        (
            {"kind": "adapter", "running": False,
             "problem": {"label": "Sample", "notice": "is not installed."}},
            "Not connected",
            "/shijhon/catalog",
            "Check it on Catalog",
        ),
        ({"kind": "addon", "running": False, "problem": None}, "Not connected yet", "#restart",
         "Restart"),
        ({"kind": "addon", "running": True, "resting": NOW + 60}, "Resting after errors",
         "/shijhon/catalog", "See it on Catalog"),
        (
            {"kind": "addon", "running": True, "resting": None,
             "check": {"ok": False, "at": NOW, "error": "timeout"}},
            "Not answering",
            "/shijhon/catalog",
            "Check it on Catalog",
        ),
    ],
)  # fmt: skip
def test_each_catalog_problem_links_to_its_fix(render, catalog, words, href, link) -> None:
    html = render(catalog=catalog, chain=[addon("Fine")])
    found = tile(html, "Catalog")
    assert f"<span>{words}</span>" in found
    assert f'<a class="health-link" href="{href}">{link}</a>' in found
    assert re.search(r'<a href="/shijhon/catalog">Change on Catalog</a>', html)


def ready(**states: str) -> dict[str, dict[str, str]]:
    """The readiness results as the view gives them (``_readiness_view``)."""
    from shijhon.dashboard.diagnostics_pages import _readiness_view
    from shijhon.health import Report, Result

    every = {"navidrome": "answering", "library": "ready", "writes": "allowed", **states}
    return _readiness_view(Report(tuple(Result(k, v) for k, v in every.items())))


@pytest.mark.parametrize(
    ("states", "words", "detail"),
    [
        ({"writes": "purges"}, "Catalog additions paused", "it removes missing files"),
        (
            {"writes": "purges as declared"},
            "Catalog additions paused",
            "[navidrome] purge_missing in Shijhon&#39;s configuration declares",
        ),
        ({"writes": "unknown"}, "Catalog additions paused", "does not show its configuration"),
        ({"navidrome": "refused", "library": "unknown"}, "Sign-in refused", "name or password"),
        ({"navidrome": "not admin"}, "Not an admin", "not a Navidrome admin"),
        ({"library": "not visible"}, "Library not visible", "or the account cannot see it"),
        ({"library": "no access"}, "Library no access", "cannot read the configured library"),
        ({"library": "preparing"}, "Preparing the library", "for the first time"),
        ({"version": "older"}, "Navidrome too old", "older than the version Shijhon needs"),
    ],
)
def test_the_navidrome_tile_says_the_real_decision(render, states, words, detail) -> None:
    """Not a green tile while catalog additions are paused or apps can't use the library
    (the write gate's decision, the administrator's declared value included)."""
    found = tile(render(readiness=ready(**states)), "Navidrome")
    assert words in found and detail in found
    assert "led-ok" not in found


def test_the_navidrome_section_says_why_additions_are_paused_and_what_to_do(render) -> None:
    from shijhon.dashboard.diagnostics_pages import _readiness_view
    from shijhon.health import Report, Result

    purges = Result("writes", "purges", 'Scanner.PurgeMissing is "always".')
    view = _readiness_view(
        Report((Result("navidrome", "answering"), Result("library", "ready"), purges))
    )
    html = render(readiness=view)
    section = html[html.index('id="navidrome-title"') : html.index('id="addons-title"')]
    assert "<dt>Catalog additions</dt>" in section
    assert "Paused: Navidrome&#39;s configuration says it removes missing files" in section
    assert "Scanner.PurgeMissing is &#34;always&#34;." in section
    assert "ND_SCANNER_PURGEMISSING=never" in section
    allowed = render(readiness=ready())
    assert "led-ok" in tile(allowed, "Navidrome")
    assert "Allowed: Navidrome&#39;s configuration says it keeps missing files" in allowed
    declared = render(readiness=ready(writes="allowed as declared"))
    assert "declares that it keeps missing files" in declared


def test_keep_the_new_grouping_submits_the_rule_the_page_shows(render) -> None:
    """The rule shown and the one the form keeps come from the same result."""
    from shijhon.dashboard.diagnostics_pages import _readiness_view
    from shijhon.health import Report, Result

    changed = Result("grouping", "changed", 'Noted "folder", now "album,albumartistid".',
                     "album,albumartistid")  # fmt: skip
    view = _readiness_view(
        Report((Result("navidrome", "answering"), Result("library", "ready"), changed))
    )
    html = render(readiness=view)
    section = html[html.index('id="navidrome-title"') : html.index('id="addons-title"')]
    assert "now &#34;album,albumartistid&#34;." in section
    assert '<input type="hidden" name="rule" value="album,albumartistid">' in section


@pytest.mark.parametrize(
    ("states", "nd", "tile_words", "alert", "step"),
    [
        # a wrong password: the page's own ping fails too, but Navidrome answers
        ({"navidrome": "refused", "library": "unknown"}, {"answering": False,
         "error": "ping: Wrong username or password"}, "Sign-in refused",
         "Navidrome refuses Shijhon&#39;s service account", "Check [navidrome] user"),
        ({"library": "no access"}, {}, "Library no access", None,
         "Give the account access to that library"),
        ({"library": "not visible"}, {}, "Library not visible", None,
         "or give the service account access to that library"),
        ({"navidrome": "not answering", "library": "unknown"}, {"answering": False,
         "error": "ping: ConnectError"}, "Not answering", "Navidrome is not answering",
         "Check that Navidrome is running"),
    ],
)  # fmt: skip
def test_diagnostics_and_check_give_the_same_remedy(
    render, states, nd, tile_words, alert, step
) -> None:
    """Review should-fix 5: the shared result drives the tile, the alert and the rows; the
    remedy is the one ``shijhon check`` prints, from the same states."""
    from shijhon.health import Report

    html = render(readiness=ready(**states), nd={**ANSWERING, **nd})
    assert tile_words in tile(html, "Navidrome")
    if alert:
        assert f'<p class="notice-title">{alert}' in html
    if tile_words != "Not answering":
        assert "Navidrome is not answering" not in html
    assert step in html
    every = {"navidrome": "answering", "library": "ready", "writes": "allowed", **states}
    printed = " ".join(" ".join(Report.from_health(every).lines()).split())
    assert step.replace("&#39;", "'") in printed


def test_connected_apps_and_the_report(render) -> None:
    apps = [
        {"name": "Some Player", "last": NOW, "requests": 9, "style": "Artists and albums (ID3)",
         "catalog": "Its views can show them", "search": "Searches the server"},
        {"name": "", "last": NOW, "requests": 2, "style": "Navidrome's own",
         "catalog": "The views it used don't show them", "search": "Not known yet"},
    ]  # fmt: skip
    html = render(apps=apps, report="Shijhon diagnostics report\n<tag>")
    section = html[html.index('id="apps-title"') : html.index('id="navidrome-title"')]
    assert '<td data-label="App">Some Player</td>' in section
    assert "Navidrome's own API" in section and "That part is a guess." in section
    assert "devices running the same app share a row" in section
    assert "while folder views and apps set up as a Navidrome server" in section
    later = render(apps=apps, folders_show_catalog=True)  # (part C's folder methods)
    assert "artist and album views and folder views can carry" in later
    assert 'data-copy-report="report-text" hidden>Copy report</button>' in html
    assert ">Shijhon diagnostics report\n&lt;tag&gt;</textarea>" in html
    assert "/static/diagnostics.js" in html
    empty = render(apps=[])
    assert "No app has connected since Shijhon started." in empty


ANSWERING = {"answering": True, "took_ms": 3, "version": "", "songs": None}

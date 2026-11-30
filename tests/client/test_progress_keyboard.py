"""A real keyboard in headless Chromium: Tab to a control of a page part that updates by
itself, wait for updates, and press on - the focus stays on that control.

Runs where Playwright is installed (``tests/client/test_chromium.py`` says how).
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pw = pytest.importorskip("playwright.sync_api")
pytestmark = [pytest.mark.client]

STATIC = Path(__file__).parents[2] / "src/shijhon/dashboard/static"
ORIGIN = "http://dashboard.test"


def _part(count: int) -> str:
    done = count >= 6
    return f"""
<section id="progress" data-live {"" if done else 'data-running data-live-every="60"'}>
  <p role="status" aria-live="polite" id="status">{count} of 6 songs</p>
  <a href="#details" id="details-link">Details</a>
  <details><summary>Songs that failed</summary><p>None.</p></details>
  {
        ""
        if done
        else '<form action="/shijhon/downloads/7/cancel" method="post">'
        f'<button name="act" value="cancel">Cancel ({6 - count} left)</button></form>'
    }
</section>"""


def _page(count: int) -> str:
    return (
        "<!doctype html><title>Downloads</title><a href='#top' id='before'>Before</a>"
        + _part(count)
        + "<a href='#after' id='after'>After</a><script src='/static/progress.js' defer></script>"
    )


@pytest.fixture
def page() -> Iterator[Any]:
    with pw.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch()
        except pw.Error as exc:  # the package without its browser
            pytest.skip(f"Chromium is not installed for Playwright: {exc.message[:80]}")
        page = browser.new_page()
        reads = {"count": 1}

        def answer(route: Any) -> None:
            url = route.request.url
            if url.endswith("/static/progress.js"):
                route.fulfill(
                    body=(STATIC / "progress.js").read_text(), content_type="text/javascript"
                )
            elif "part=progress" in url:
                reads["count"] += 1
                route.fulfill(body=_page(reads["count"]), content_type="text/html")
            else:
                route.fulfill(body=_page(1), content_type="text/html")

        page.route(f"{ORIGIN}/**", answer)
        page.goto(f"{ORIGIN}/shijhon/downloads")
        try:
            yield page
        finally:
            browser.close()


def _focused(page: Any) -> str:
    return str(
        page.evaluate(
            "document.activeElement.id || document.activeElement.tagName.toLowerCase()"
            " + ':' + document.activeElement.textContent.trim()"
        )
    )


def test_tab_and_enter_keep_their_place_while_the_part_updates(page: Any) -> None:
    page.keyboard.press("Tab")  # Before
    page.keyboard.press("Tab")  # Details
    assert _focused(page) == "details-link"
    page.wait_for_function("document.getElementById('status').textContent.startsWith('2 ')")
    assert _focused(page) == "details-link"
    page.keyboard.press("Tab")  # the folded part's summary
    assert _focused(page) == "summary:Songs that failed"
    page.keyboard.press("Enter")  # opened with the keyboard
    page.wait_for_function("document.getElementById('status').textContent.startsWith('4 ')")
    assert _focused(page) == "summary:Songs that failed"
    assert page.evaluate("document.querySelector('#progress details').open") is True
    page.keyboard.press("Tab")  # the button, whose words change with every update
    assert _focused(page).startswith("button:Cancel (")
    page.wait_for_function("document.getElementById('status').textContent.startsWith('5 ')")
    assert _focused(page) == "button:Cancel (1 left)"
    # The work ends and the button is gone: the part itself has the focus, and the next
    # Tab goes on inside it instead of starting at the top of the page.
    page.wait_for_function("document.getElementById('status').textContent.startsWith('6 ')")
    assert _focused(page) == "progress"
    page.keyboard.press("Tab")
    assert _focused(page) == "details-link"

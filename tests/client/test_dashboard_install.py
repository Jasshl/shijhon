"""Installable dashboard under a path shared with another application."""

import pytest

from tests.acceptance.test_path_prefix import Site
from tests.acceptance.test_path_prefix import same as same
from tests.harness.navidrome import ADMIN_PASSWORD, ADMIN_USER

pw = pytest.importorskip("playwright.sync_api")
pytestmark = [pytest.mark.client]


def test_standalone_dashboard_and_private_offline_fallback(same: Site) -> None:
    root = same.base + "/shijhon/"
    with pw.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page(viewport={"width": 375, "height": 810})
            page.goto(root + "home")
            page.locator('input[name="username"]').fill(ADMIN_USER)
            page.locator('input[name="password"]').fill(ADMIN_PASSWORD)
            page.get_by_role("button", name="Sign in", exact=True).click()
            page.wait_for_url(root + "home")
            page.wait_for_function("navigator.serviceWorker.getRegistration().then(r => r?.active)")
            scope = page.evaluate("navigator.serviceWorker.ready.then(r => r.scope)")
            assert scope == root
            cdp = page.context.new_cdp_session(page)
            manifest = cdp.send("Page.getAppManifest")
            assert manifest["url"] == root + "manifest.webmanifest"
            assert not manifest["errors"]
            assert not cdp.send("Page.getInstallabilityErrors")["installabilityErrors"]
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.reload()
            assert page.evaluate("!!navigator.serviceWorker.controller")
            assert page.locator('input[name="csrf"]').count()
            page.context.set_offline(True)
            offline = page.goto(root + "home")
            assert offline and offline.status == 503 and offline.from_service_worker
            assert "Can't reach the server" in page.locator("h1").inner_text()
            assert not page.locator("form").count()
            assert not page.evaluate("caches.keys()")
            page.set_viewport_size({"width": 320, "height": 700})
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.context.set_offline(False)
            page.get_by_role("link", name="Try Home again").click()
            page.get_by_role("heading", name="Home", exact=True).wait_for()
            page.locator("summary:visible").filter(has_text="Menu").first.click()
            page.get_by_role("button", name="Sign out").click()
            page.wait_for_url(root + "sign-in")
            page.goto(root + "home")
            assert page.url.startswith(root + "sign-in?")
            page.goto(same.address + "/other/")
            assert not page.evaluate("navigator.serviceWorker.controller")
        finally:
            browser.close()

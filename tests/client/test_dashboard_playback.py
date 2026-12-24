"""Play and seek real songs in the dashboard with a disposable music library."""

from __future__ import annotations

import subprocess

import pytest

from tests.conftest import NavidromeFactory
from tests.harness.collection import prepare_collection
from tests.harness.dashboard import Browser
from tests.harness.delivery import delivery_world
from tests.harness.library import Album, Track, write_album
from tests.harness.navidrome import ADMIN_PASSWORD, ADMIN_USER
from tests.harness.replay import Replay

pw = pytest.importorskip("playwright.sync_api")
pytestmark = [pytest.mark.client]


def test_play_and_seek_past_fifteen_seconds(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> None:
    nd = navidrome_factory()
    formats = ("flac", "mp3", "m4a", "alac", "wma")
    for fmt in formats:
        song = Track("Meadow " + fmt, 1, seconds=42)
        original_format = "flac" if fmt in ("alac", "wma") else fmt
        album = Album("Night Meadow", fmt + " lantern", (song,), fmt=original_format)
        (original,) = write_album(nd.music, album)
        if fmt in ("alac", "wma"):
            # Unsupported in some browsers even when they play AAC in MP4.
            target = original.with_suffix(".m4a" if fmt == "alac" else ".wma")
            codec = "alac" if fmt == "alac" else "wmav2"
            subprocess.run(
                ["ffmpeg", "-v", "error", "-i", original, "-map", "0:a:0", "-c:a", codec, target],
                check=True,
                timeout=30,
            )
            original.unlink()
    nd.scan(full=True)
    with (
        delivery_world(nd, tmp_path_factory.mktemp("seek"), catalog=Replay().catalog()) as world,
        pw.sync_playwright() as playwright,
    ):
        try:
            browser = playwright.chromium.launch()
        except pw.Error as exc:
            pytest.skip(f"Chromium is not installed for Playwright: {exc.message[:80]}")
        prepare_collection(nd, world.server)
        base = world.server.base_url.rstrip("/")
        session = Browser(base)
        try:
            assert session.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
            page = browser.new_page()
            page.set_default_timeout(60000)
            page.context.add_cookies(
                [{"name": k, "value": v, "url": base} for k, v in session.http.cookies.items()]
            )
            # A visit to Home installs the dashboard worker. Media ranges must
            # still go to the server once the window is under its control.
            page.goto(base + "/shijhon/home")
            page.wait_for_function("navigator.serviceWorker.getRegistration().then(r => r?.active)")
            for fmt in formats:
                page.goto(base + f"/shijhon/collection?show=server&scope=song&search=Meadow+{fmt}")
                assert page.evaluate("!!navigator.serviceWorker.controller")
                link = page.locator("[data-song-preview]")
                link.click()
                audio = page.locator(".song-player audio")
                audio.evaluate("a => a.muted = true")
                page.wait_for_function(
                    """() => {
                      const a = document.querySelector('.song-player audio');
                      return a && a.duration > 41 && !a.paused && a.currentTime > .1;
                    }"""
                )
                assert 41.9 < audio.evaluate("a => a.duration") < 42.2
                if fmt == "wma":
                    assert audio.evaluate("a => a.currentSrc.startsWith('blob:')")
                for position in (14.95, 31.5, 6):
                    audio.evaluate("(a, t) => { a.currentTime = t; }", position)
                    page.wait_for_function(
                        """t => {
                          const a = document.querySelector('.song-player audio');
                          return a && !a.seeking && !a.paused && a.currentTime > t + .1
                            && a.currentTime < t + 5;
                        }""",
                        arg=position,
                    )
                link.click()
                assert audio.count() == 0
        finally:
            session.close()
            browser.close()

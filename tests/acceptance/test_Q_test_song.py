"""The Add-ons page's "Play a test song": the catalog's first song for a term goes through
the add-ons' plan once; the page says which add-on answered, how fast and in which format,
and plays the song's first bytes - and nothing is written into the library."""

from __future__ import annotations

import re
from collections.abc import Iterator

import pytest

from tests.conftest import NavidromeFactory
from tests.harness.dashboard import PATH, Browser
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.fake_addon import FakeTrack
from tests.harness.navidrome import ADMIN_PASSWORD, ADMIN_USER
from tests.harness.replay import Replay

LISTENER, LISTENER_PASSWORD = "listener", "listener-password-for-tests"
TERM = "restless islands"  # the demo catalog's search: "Burning Engines" comes first
FIRST, SECOND = "ZZSHJ0000146", "ZZSHJ0000147"


@pytest.fixture(scope="module")
def world(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[DeliveryWorld]:
    nd = navidrome_factory()
    nd.create_user(LISTENER, LISTENER_PASSWORD)
    tmp = tmp_path_factory.mktemp("test-song")
    # (No warm-ahead: a listener's play in an earlier test would ask the later test's
    # add-on for the next songs two seconds on, and its remembered miss would be the
    # listener's own.)
    with delivery_world(
        nd, tmp, catalog=Replay().catalog(), max_wait_seconds=6.0, warm_ahead_depth=0
    ) as w:
        w.app.dashboard.attempts.limit = 10_000
        yield w


@pytest.fixture
def admin(world: DeliveryWorld) -> Iterator[Browser]:
    world.clear_sources()
    browser = Browser(world.server.base_url)
    assert browser.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
    yield browser
    browser.close()
    world.clear_sources()


def run_test(browser: Browser, **fields: str) -> str:
    sent = browser.post("addons/test-song", {"csrf": browser.csrf(), **fields})
    assert sent.status_code == 303 and sent.headers["location"] == f"{PATH}/addons#test-song"
    page = browser.get("addons")
    assert page.status_code == 200
    return page.text


def written(world: DeliveryWorld) -> tuple[int, int, int]:
    """What a library write would change: placeholder files, their rows, the releases."""

    async def releases() -> int:
        row = await world.services.store.fetchone("SELECT count(*) AS n FROM releases")
        return int(row["n"]) if row else 0

    return len(world.placeholder_files()), world.placeholder_rows(), world.server.call(releases)


def test_a_song_that_plays_names_its_add_on_time_and_format(
    world: DeliveryWorld, admin: Browser
) -> None:
    quiet, answering = world.addon("Quiet"), world.addon("Answering")
    world.add_source(quiet)
    world.add_source(answering)
    audio = world.audio("test-song", "mp3", seconds=3)
    answering.add(FakeTrack(isrc=FIRST, audio=audio, content_type="audio/mpeg"))
    before = written(world)
    empty = admin.get("addons").text
    assert 'id="test-song"' in empty and 'class="test-result"' not in empty
    page = run_test(admin, q=f"  {TERM} ")
    assert 'data-outcome="played"' in page
    assert "<strong>Burning Engines</strong> by BrokenMeadow" in page
    assert "<strong>This song plays.</strong> Answering sent audio after " in page
    assert ", as MP3" in page
    # The plan ran as for a play: the add-on without the song was asked first.
    assert "What the add-ons did" in page and "Quiet" in page
    assert quiet.requests("resolve-isrc") and answering.requests("audio")
    # The first bytes play in the page, in ranges as a browser asks for them, under an
    # address of this result's own.
    found = re.search(rf'src="{PATH}/(addons/test-song/audio/[0-9a-f]{{16}})"', page)
    assert found, "no player on the page"
    player = found.group(1)
    whole = admin.get(player)
    assert whole.status_code == 200 and whole.content == audio.read_bytes()
    assert whole.headers["content-type"] == "audio/mpeg"
    part = admin.get(player, headers={"range": "bytes=2-5"})
    assert part.status_code == 206 and part.content == audio.read_bytes()[2:6]
    assert part.headers["content-range"] == f"bytes 2-5/{audio.stat().st_size}"
    end = admin.get(player, headers={"range": "bytes=-4"})
    assert end.status_code == 206 and end.content == audio.read_bytes()[-4:]
    past = admin.get(player, headers={"range": "bytes=99999999-"})
    assert past.status_code == 416
    assert admin.get("addons/test-song/audio/0000000000000000").status_code == 410
    # A test is no listener's play: it plays under a name of its own, so the song is not
    # recorded as played, and no link of it is kept, under its catalog track.
    deliverer = world.services.deliverer
    key = f"demo:{_ref(world, FIRST)}"
    assert key not in deliverer._heard and deliverer.pinned(key) is None
    # A listener plays the song, then a test runs beside it: the listener's record of the
    # play and its link are the same object, untouched, afterwards.
    listener = world.client()
    found = listener.ok("search3", [("query", TERM)])["searchResult3"]
    song = next(s["id"] for s in found["song"] if s["title"] == "Burning Engines")
    assert listener.request("stream", {"id": song}).content == world.coming_form(song, audio)
    link = deliverer.pinned(key)
    assert link is not None and key in deliverer._heard
    run_test(admin, q=TERM)
    assert deliverer.pinned(key) is link and key in deliverer._heard
    assert "media-src 'self'" in admin.get("addons").headers["content-security-policy"]
    # Nothing was written into the library, and Diagnostics has the start.
    assert written(world) == before
    assert "Burning Engines" in admin.get("diagnostics").text
    # A test that played is remembered as the installation's third first step.
    assert saved_step(world) == {"test_song": "true"}
    # The other results can be tried: the second has no audio anywhere.
    assert f'name="pick" value="demo:{_ref(world, SECOND)}"' in page
    missing = run_test(admin, q=TERM, pick=f"demo:{_ref(world, SECOND)}")
    assert 'data-outcome="no_audio"' in missing
    assert "<strong>Wild Cities</strong> by BrokenMeadow" in missing
    assert "<strong>No audio.</strong>" in missing
    assert admin.get(player).status_code == 404  # (the test that followed has no audio)
    assert written(world) == before


def saved_step(world: DeliveryWorld) -> dict[str, str]:
    async def read() -> dict[str, str]:
        rows = await world.services.store.fetchall(
            "SELECT key, value FROM saved_settings WHERE section = 'first-steps'"
        )
        return {row["key"]: row["value"] for row in rows}

    return world.server.call(read)


def _ref(world: DeliveryWorld, isrc: str) -> str:
    async def find() -> str:
        catalog = world.services.catalog
        assert catalog is not None
        found = await catalog.search(TERM, 6)
        return next(song.ref.id for song in found.songs if song.isrc == isrc)

    return world.server.call(find)


def test_what_is_missing_is_said(world: DeliveryWorld, admin: Browser) -> None:
    # Without add-ons the page has no test; with one that is off, it says what is missing.
    assert 'id="test-song"' not in admin.get("addons").text
    addon = world.addon("Off")
    source = world.add_source(addon)
    world.server.call(lambda: world.services.sources.set_enabled(source, False))
    page = admin.get("addons").text
    assert "No add-on for audio is on" in page
    assert f'action="{PATH}/addons/test-song"' not in page
    assert 'data-outcome="no_addons"' in run_test(admin, q=TERM)
    world.server.call(lambda: world.services.sources.set_enabled(source, True))
    # Words the catalog has no song for, and no words at all.
    nothing = run_test(admin, q="no such words anywhere")
    assert 'data-outcome="no_results"' in nothing
    assert "The catalog found no song for “no such words anywhere”." in nothing
    blank = run_test(admin, q="   ")
    assert "Type a song&#39;s title, an artist or an album to test with." in blank
    assert 'class="test-result"' not in blank
    # A song of another catalog is not asked for.
    other = run_test(admin, q=TERM, pick="other:123")
    assert 'data-outcome="catalog"' in other and not addon.requests("audio")


def _fold(page: str) -> str:
    """The test song's opening tag: a folded section."""
    found = re.search(r'<details class="[^"]*" id="test-song"[^>]*>', page)
    assert found, "the test song is not a folded section"
    return found.group(0)


def test_the_test_song_is_folded_below_add_add_on(world: DeliveryWorld, admin: Browser) -> None:
    # Folded at first, at the page's end, after the form that adds an add-on.
    world.add_source(world.addon("Answering"))
    page = admin.get("addons").text
    assert " open" not in _fold(page)
    assert page.index('id="add-title"') < page.index('id="test-song"')
    assert '<summary><span class="more-title" id="test-title">Play a test song</span>' in page
    assert f'src="{PATH}/static/addon_test_song.js"' in page
    # A test's answer opens it, so the result is not hidden behind a click.
    answered = run_test(admin, q=TERM)
    assert _fold(answered).endswith(" open>") and 'class="test-result"' in answered
    assert answered.index('id="add-title"') < answered.index('id="test-song"')
    # So does the words that a test needs something typed.
    blank = run_test(admin, q="   ")
    assert 'class="test-result"' not in blank and _fold(blank).endswith(" open>")
    # Another visit, with nothing remembered of a test, finds it folded again.
    fresh = Browser(world.server.base_url)
    try:
        assert fresh.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
        assert " open" not in _fold(fresh.get("addons").text)
    finally:
        fresh.close()


def test_only_an_administrator_tests(world: DeliveryWorld, admin: Browser) -> None:
    listener = Browser(world.server.base_url)
    try:
        assert listener.sign_in(LISTENER, LISTENER_PASSWORD).status_code == 303
        csrf = listener.csrf()
        assert listener.post("addons/test-song", {"csrf": csrf, "q": TERM}).status_code == 403
        assert listener.get("addons/test-song/audio/0000000000000000").status_code == 403
    finally:
        listener.close()
    assert admin.post("addons/test-song", {"q": TERM}).status_code == 403  # no form token


def test_what_a_test_found_missing_never_keeps_a_listener_s_play_from_asking(
    world: DeliveryWorld, admin: Browser
) -> None:
    """The add-on lacked the song when it was tested; then it has it. A listener's play
    asks it and plays: the test's miss was remembered under the test's own name. (The
    second result: no listener of this module has played it, so no kept audio of an
    earlier play answers instead.)"""
    addon = world.addon("Late")
    world.add_source(addon)
    missing = run_test(admin, q=TERM, pick=f"demo:{_ref(world, SECOND)}")
    assert 'data-outcome="no_audio"' in missing
    looked_up = len(addon.requests("resolve-isrc"))
    assert looked_up >= 1
    audio = world.audio("late-song", "mp3", seconds=3)
    addon.add(FakeTrack(isrc=SECOND, audio=audio, content_type="audio/mpeg"))

    ref = _ref(world, SECOND)

    async def title() -> str:
        catalog = world.services.catalog
        assert catalog is not None
        return (await catalog.song(ref)).title

    listener = world.client()
    found = listener.ok("search3", [("query", TERM)])["searchResult3"]
    wanted = world.server.call(title)
    song = next(s["id"] for s in found["song"] if s["title"] == wanted)
    assert listener.request("stream", {"id": song}).content == world.coming_form(song, audio)
    assert len(addon.requests("resolve-isrc")) > looked_up

"""One person's listening, creation and preview decisions stay on their own Home."""

import re
from unittest.mock import AsyncMock

from shijhon.playlists.model import Definition, Suggestion, Track
from shijhon.playlists.requests import PlaylistRequest
from tests.acceptance.test_discovery_pages import listeners as listeners
from tests.acceptance.test_G_new_releases import Scene
from tests.acceptance.test_G_new_releases import scene as scene
from tests.acceptance.test_R_playlists import wait_state
from tests.harness.dashboard import forms


def test_dismissal_only_removes_the_owners_failed_notices_as_seen(scene: Scene, listeners):
    mine, other = listeners
    service = scene.world.services.playlists
    assert service
    repo = service.repo
    action = "/shijhon/home/dismiss"

    async def add(owner, name, state="failed"):
        mix = await repo.create(owner, Definition(name=name))
        await repo.store.execute(
            "INSERT INTO playlist_runs(id,mix,created,state,error) VALUES (?,?,1,?,?)",
            [mix, mix, state, "Unavailable <today>" if state == "failed" else ""],
        )
        return mix

    theirs = scene.call(lambda: add(scene.other, "Other listener"))
    review = scene.call(lambda: add(scene.owner, "Check these songs", "preview"))
    uncertain = scene.call(lambda: add(scene.owner, "Check publication", "uncertain"))
    for i in range(7):
        scene.call(lambda i=i: add(scene.owner, f"Draft {i}"))

    async def request_missing_song():
        spec = PlaylistRequest(
            name="Draft 7",
            tracks=[Suggestion(artist="Teal Pines", title="Lake Lanterns")],
            require_all=True,
            preview=True,
        )
        async with service.changes:
            mix, _ = await service.requests.create(scene.owner, "missing-song", spec)
            return mix, (await repo.runs(mix))[0]["id"]

    latest, run = scene.call(request_missing_song)
    before = wait_state(scene.world, run, ("failed", "preview"))
    assert before["state"] == "failed"
    home = mine.get("home").text
    assert "8 failed requests" in home and "Other listener" not in home
    assert "Unavailable &lt;today&gt;" in home and "View all 8 failures" in home
    all_rows = mine.get("home?failures=0").text
    assert all_rows.count('name="notice"') == 8
    form = forms(all_rows)[action]
    single = re.search(r'name="notice" value="(\d+)"', all_rows)[1]
    clear = re.search(r'name="through" value="(\d+)"', all_rows)[1]
    assert mine.post(action, {"notice": single}).status_code == 403
    assert other.post(action, {**form, "notice": single}).status_code == 403
    assert other.post(action, {"csrf": other.csrf(), "notice": single}).status_code == 303
    assert "Draft 7" in mine.get("home").text
    assert mine.post(action, {**form, "notice": single}).status_code == 303
    assert "Draft 7" not in mine.get("home?failures=0").text
    assert scene.call(lambda: repo.run(run)) == before
    detail = f"playlists/describe/{latest}"
    assert f'href="/shijhon/{detail}"' in mine.get("playlists").text
    assert "Retry / recheck this request" in mine.get(detail).text

    # Even a failed retry of the same run with the same error is a new notice.
    assert mine.submit(detail, {"action": "retry"}).status_code == 303
    retry = wait_state(scene.world, run, ("failed", "preview"))
    assert retry["state"] == "failed" and retry["error"] == before["error"]
    fresh = scene.call(lambda: add(scene.owner, "New failure"))
    assert mine.post(action, {**form, "through": clear}).status_code == 303
    remaining = mine.get("home").text
    assert "2 failed requests" in remaining and "Draft 7" in remaining
    assert f"/playlists/{fresh}" in remaining and "Draft 6" not in remaining
    through = re.search(r'name="through" value="(\d+)"', remaining)[1]
    assert mine.post(action, {**form, "through": through}).status_code == 303
    cleared = mine.get("home").text
    assert 'id="failed-requests"' not in cleared
    assert f"/playlists/{review}" in cleared and f"/playlists/{uncertain}" in cleared
    assert f"/playlists/{theirs}" in other.get("home").text
    assert scene.call(lambda: repo.run(run)) == retry


def test_catalog_artist_follow_returns_to_the_same_artist(scene: Scene, listeners):
    mine, other = listeners
    artist = "sh.ar.demo.900000147"
    url = f"collection/catalog?artist={artist}&q=paper"
    page = mine.get(url).text
    assert "Iron Wolves" in page and "Always follow" in page
    assert "Always follow" not in other.get(url).text
    action = "/shijhon/new-releases/follow"
    form = forms(page)[action]
    assert form["artist"] == artist and form["origin"] == "catalog"
    result = mine.post(action, {**form, "follow": "always"})
    try:
        assert result.status_code == 303
        assert result.headers["location"] == f"/shijhon/{url}&offset=0"
        assert 'value="always" aria-pressed="true"' in mine.get(result.headers["location"]).text
    finally:
        mine.post(action, {**form, "follow": "auto"})


def test_home_opens_personally_and_an_old_tab_cannot_load_another_accounts_picks(
    scene: Scene, listeners, monkeypatch
):
    mine, other = listeners
    for browser in listeners:
        assert browser.get("").headers["location"] == "/shijhon/home"
        assert browser.get("sign-in").headers["location"] == "/shijhon/home"
    first = mine.get("home")
    assert first.status_code == 200 and "<h1>Home</h1>" in first.text
    assert "Made for you" in first.text and "Start Daily Mix and refresh daily" in first.text
    assert "collection/catalog?album=sh.al." in first.text
    assert "collection/catalog?album=sh.al." not in other.get("home").text
    assert "media-src 'self'" in first.headers["content-security-policy"]
    page_token = re.search(r'data-page="([^"]+)"', first.text)[1]
    track = Track(id="example", artist="Midwinter", title="Snowfall")
    picks = AsyncMock(return_value=[track])
    monkeypatch.setattr("shijhon.dashboard.home.suggestions", picks)
    fragment = "home/suggestions?part=songs"
    headers = {"X-Shijhon-Page": page_token}
    assert other.get(fragment, headers=headers).status_code == 403
    assert mine.get(fragment).status_code == 403
    picks.assert_not_awaited()
    snippet = mine.get(fragment, headers=headers)
    assert snippet.status_code == 200 and "data-personal-picks" in snippet.text
    assert "Snowfall" in snippet.text and "Start a mix from this song" in snippet.text
    assert "Snowfall" in mine.get("home/suggestions").text


def test_starting_a_preset_twice_opens_the_same_mix_and_another_listener_gets_their_own(
    scene: Scene, listeners
):
    mine, other = listeners
    service = scene.world.services.playlists
    assert service
    form = {"start": "daily_mix", "request_key": "test-key-for-a-personal-daily-mix"}
    assert mine.post("playlists", form).status_code == 403
    form["csrf"] = mine.csrf()
    saved = mine.post("playlists", form)
    assert saved.status_code == 303, saved.text
    url = saved.headers["location"]
    assert other.get(url).status_code != 200 or "Daily Mix" not in other.get(url).text
    for key in (form["request_key"], "second-tab-daily-mix"):
        result = mine.post("playlists", {**form, "request_key": key})
        assert result.headers["location"] == url
    home = mine.get("home")
    assert url in home.text and 'value="daily_mix"' not in home.text
    assert 'value="daily_mix"' in other.get("home").text
    row = scene.call(lambda: service.repo.mix(url.rsplit("/", 1)[-1], scene.owner))
    assert '"preset":"daily_mix"' in row["definition"]


def test_release_card_does_not_activate_a_different_schedule(scene: Scene, listeners):
    mine, _ = listeners
    reply = mine.post(
        "playlists",
        {
            "origin": "discovery",
            "start": "new_from_artists",
            "refresh": "weekly",
            "request_key": "old-release-card",
            "csrf": mine.csrf(),
        },
    )
    assert reply.status_code == 200 and "The release schedule changed" in reply.text
    assert 'value="new_from_artists"' in mine.get("home").text


def test_history_presets_offer_settings_when_learning_is_off(scene: Scene, listeners):
    mine, other = listeners
    settings = "discovery/settings"
    try:
        assert mine.submit(settings, {"stop_learning": "true"}).status_code == 303
        home = mine.get("home").text
        assert 'value="on_repeat"' not in home and 'value="hidden_gems"' not in home
        assert 'value="rediscover"' not in home and 'value="discover_weekly"' in home
        assert "Requires learning from listening" in home
        assert 'value="on_repeat"' in other.get("home").text
        refusal = mine.post(
            "playlists",
            {
                "origin": "discovery",
                "start": "on_repeat",
                "refresh": "daily",
                "csrf": mine.csrf(),
                "request_key": "refuse-stale-learning-card",
            },
        )
        assert "This mix needs listening history." in refusal.text
    finally:
        assert mine.submit(settings, {"stop_learning": "false"}).status_code == 303

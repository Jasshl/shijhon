"""Discovery workflows against disposable stock Navidrome and synthetic history."""

from __future__ import annotations

import dataclasses
import hashlib
import html
import json
import re
import shutil
import time
from collections.abc import Awaitable, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from aiolimiter import AsyncLimiter
from pydantic import SecretStr

from shijhon.catalog.base import SearchResults
from shijhon.catalog.cache import CachedCatalog
from shijhon.catalog.model import CatalogRef, CatalogRelease, release_from_data
from shijhon.dashboard import app as dashboard_app
from shijhon.dashboard import auth as dashboard_auth
from shijhon.dashboard import signin_pages
from shijhon.dashboard.auth import SUPERSEDED, navidrome_login, recorded_epoch
from shijhon.dashboard.core import SESSION_COOKIE
from shijhon.dashboard.playlists import definition
from shijhon.playlists.model import (
    NO_SAVED_SIGN_IN,
    REFUSED_FOR_NOW,
    Connection,
    Definition,
    PlaylistError,
    Track,
    fingerprint,
)
from shijhon.playlists.service import Playlists, release_fingerprint
from tests.conftest import NavidromeFactory
from tests.harness.agents import consent_page
from tests.harness.dashboard import FREE_SOURCES, LASTFM_SOURCES, PATH, Browser, forms
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.library import Album, write_album
from tests.harness.library import Track as OwnedTrack
from tests.harness.navidrome import ADMIN_PASSWORD, ADMIN_USER
from tests.harness.replay import Replay, fixture

RELEASE = release_from_data(fixture("album-twins-explicit")["body"])
SONGS = RELEASE.tracks[:3]
HISTORY_KEY = "invented-history-key-381"


@pytest.fixture(scope="module")
def world(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[DeliveryWorld]:
    nd = navidrome_factory()
    nd.native(
        "POST",
        "user",
        json={
            "userName": "helper",
            "name": "helper",
            "password": "invented-helper-password",
            "isAdmin": True,
        },
    )
    catalog = Replay().catalog()

    async def search(term: str, limit: int = 20) -> SearchResults:
        return SearchResults(songs=tuple(s for s in SONGS if s.title in term))

    catalog.search = search  # type: ignore[method-assign]
    with delivery_world(nd, tmp_path_factory.mktemp("playlist"), catalog=catalog, agents=True) as w:
        w.app.dashboard.attempts.limit = 10000
        service = w.services.playlists
        assert service

        async def install() -> None:
            await service.history.http.aclose()

            def response(request: httpx.Request) -> httpx.Response:
                method = request.url.params["method"]
                if method == "user.getRecentTracks":
                    body: dict[str, Any] = {
                        "recenttracks": {
                            "@attr": {
                                "totalPages": "1",
                                "total": "1",
                                "perPage": "200",
                                "page": "1",
                            },
                            "track": [
                                {
                                    "artist": {"#text": "Invented seed artist"},
                                    "name": "Invented seed",
                                    "album": {"#text": "Seed release"},
                                    "date": {"uts": str(int(time.time()) - 86400)},
                                }
                            ],
                        }
                    }
                elif method in ("track.getTopTags", "artist.getTopTags", "album.getTopTags"):
                    body = {"toptags": {"tag": []}}
                elif method == "track.getSimilar":
                    body = {
                        "similartracks": {
                            "track": [
                                {"name": s.title, "artist": {"name": s.artist}, "match": "1"}
                                for s in SONGS
                            ]
                        }
                    }
                else:
                    song = next((s for s in SONGS if s.title == request.url.params["track"]), None)
                    body = {
                        "track": {
                            "duration": str(song.duration_ms if song else 0),
                            "album": {"title": RELEASE.title if song else "Seed release"},
                        }
                    }
                return httpx.Response(200, json=body)

            service.history.http = httpx.AsyncClient(transport=httpx.MockTransport(response))
            service.history.pace = AsyncLimiter(10000, 1)

        w.server.call(install)
        yield w


@pytest.fixture
def admin(world: DeliveryWorld) -> Iterator[Browser]:
    browser = Browser(world.server.base_url)
    assert browser.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
    if not browser.form("playlists", "playlists/connection").get("history_user"):
        response = browser.submit(
            "playlists",
            {
                "history_user": "invented-history",
                "history_key": HISTORY_KEY,
                "history_source": "manual",
                **LASTFM_SOURCES,
            },
            "playlists/connection",
        )
        assert response.status_code == 303, response.text
    yield browser
    browser.close()


async def connected_admin(service: Playlists) -> Connection:
    row = await service.repo.store.fetchone(
        "SELECT id FROM playlist_owners WHERE username=?", [ADMIN_USER]
    )
    assert row
    return await service.connection(row["id"])


def wait_state(world: DeliveryWorld, ident: str, states: tuple[str, ...]) -> dict[str, Any]:
    service = world.services.playlists
    assert service
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        run = world.server.call(lambda: service.repo.run(ident))
        if run["state"] in states:
            return run
        time.sleep(0.05)
    raise AssertionError(run)


def create_mix(
    world: DeliveryWorld, admin: Browser, *, review: bool = False, refresh: str = "manual"
) -> tuple[str, dict[str, Any]]:
    response = admin.submit(
        "playlists",
        {
            "name": "Invented discovery",
            "count": "3",
            "unfamiliar_percent": "100",
            "max_per_artist": "3",
            "exclude_days": "0",
            "repeat_days": "0",
            "refresh": refresh,
            "review_before_publishing": "true" if review else "",
        },
    )
    assert response.status_code == 303, response.text
    ident = response.headers["location"].rsplit("/", 1)[1]
    service = world.services.playlists
    assert service
    runs = world.server.call(lambda: service.repo.runs(ident))
    expected = "preview" if review else "published"
    run = wait_state(world, runs[0]["id"], (expected, "failed", "uncertain"))
    assert run["state"] == expected, run
    return ident, run


def exposures(world: DeliveryWorld, run: str) -> list[tuple[str, str, str, dict[str, Any]]]:
    """What the exposure log holds of a publication: each song, in order, with the source
    and the numbers it was chosen by."""
    taste = world.services.taste
    assert taste is not None

    async def read() -> list[tuple[str, str, str, dict[str, Any]]]:
        rows = await world.services.store.fetchall(
            "SELECT owner_id, song_id, source, numbers FROM taste_exposures WHERE run=?"
            " ORDER BY position",
            [run],
        )
        return [(str(r[0]), str(r[1]), str(r[2]), json.loads(r[3])) for r in rows]

    return list(world.server.call(read))


def test_picker_and_links_supply_starting_music_only(world: DeliveryWorld, admin: Browser) -> None:
    before = world.placeholder_rows()
    link = {"artist": "Maple & Harbor", "song": "Summer | Dusk", "refresh": "daily"}
    page = admin.get("discovery", params=link)
    assert page.status_code == 200 and 'data-picker="/shijhon/discovery/picker"' in page.text
    assert re.search(r'<details id="new-mix"[^>]+ open>', page.text)
    new_mix = page.text.split('id="new-mix"', 1)[1].split("</form>", 1)[0]
    assert 'Maple & Harbor|"Summer | Dusk"</textarea>' in html.unescape(new_mix)
    assert '<option value="manual" selected>' in new_mix
    picker = "discovery/picker"
    query = {"q": SONGS[0].title}
    headers = {"X-Shijhon-Page": admin.csrf()}
    assert admin.get(picker, params=query).status_code == 403
    found = admin.get(picker, params=query, headers=headers)
    assert found.status_code == 200, found.text
    song = next(row for row in found.json()["songs"] if row["song"] == SONGS[0].title)
    assert song["preview"].startswith("/shijhon/songs/")
    assert admin.get(song["preview"]).status_code == 200
    assert found.headers["cache-control"] == "no-store"
    denied = admin.get(picker, params=query, headers={**headers, "Sec-Fetch-Site": "cross-site"})
    assert denied.status_code == 403
    another = Browser(world.server.base_url)
    try:
        assert another.get(picker, params=query).status_code == 401
        assert another.sign_in("helper", "invented-helper-password").status_code == 303
        assert another.get(picker, params=query, headers=headers).status_code == 403
        assert another.get(song["preview"]).status_code == 404
    finally:
        another.close()
    assert world.placeholder_rows() == before


def test_dashboard_preview_publish_and_owner_isolation(
    world: DeliveryWorld, admin: Browser
) -> None:
    before = world.placeholder_rows()
    ident, run = create_mix(world, admin, review=True, refresh="weekly")
    assert world.placeholder_rows() == before
    page = admin.get(f"playlists/{ident}")
    assert "Publishing adds nothing to Your library." in page.text
    preview = forms(page.text)[f"/shijhon/playlists/{ident}/action"]
    assert preview["refresh"] == "weekly"
    assert HISTORY_KEY not in page.text
    assert ADMIN_PASSWORD not in page.text
    assert len(run["data"]["selected"]) == 3
    helper = Browser(world.server.base_url)
    try:
        assert helper.sign_in("helper", "invented-helper-password").status_code == 303
        assert "Invented discovery" not in helper.get(f"playlists/{ident}").text
        assert (
            admin.post(
                f"playlists/{ident}/action", {"action": "publish", "run": run["id"]}
            ).status_code
            == 403
        )
    finally:
        helper.close()
    result = admin.post(
        f"playlists/{ident}/action",
        {
            "csrf": admin.csrf(),
            "action": "publish",
            "run": run["id"],
            "refresh": preview["refresh"],
        },
    )
    assert result.status_code == 303, result.text
    published = wait_state(world, run["id"], ("published", "failed", "uncertain"))
    assert published["state"] == "published", published
    assert world.placeholder_rows() >= before + len(RELEASE.tracks)
    assert published["data"]["native_ids"]
    assert all(not i.startswith("sh.") for i in published["data"]["native_ids"])
    service = world.services.playlists
    assert service

    async def verify() -> None:
        connected = await connected_admin(service)
        mix = await service.repo.mix(ident, connected.user_id)
        assert mix["enabled"] == 1
        saved = await service.client.playlist(connected, mix["playlist_id"])
        assert [s["id"] for s in saved["entry"]] == published["data"]["native_ids"]
        assert saved["name"] == "Invented discovery"
        assert not saved.get("public", False)
        assert mix["published"] == fingerprint(saved)
        await service.repo.store.execute("UPDATE playlist_mixes SET enabled=0 WHERE id=?", [ident])

    world.server.call(verify)
    # The account's exposure log has each published song, written with the publication.
    shown = exposures(world, run["id"])
    assert [song for _, song, _, _ in shown] == published["data"]["native_ids"]
    assert {source for _, _, source, _ in shown} == {"mix"}
    assert len({owner for owner, _, _, _ in shown}) == 1  # the administrator's alone
    assert all({"score", "unfamiliar", "source"} <= set(numbers) for _, _, _, numbers in shown)


def test_discovery_card_opens_a_mix_saved_before_history_source_was_recorded(
    world: DeliveryWorld, admin: Browser
) -> None:
    ident, run = create_mix(world, admin, review=True)
    service = world.services.playlists
    assert service and run["data"]["history_from"]
    path = f"/shijhon/playlists/{ident}"
    assert f'href="{path}"' in admin.get("discovery").text

    def save_history(data: dict[str, Any]) -> None:
        world.server.call(
            lambda: service.repo.store.execute(
                "UPDATE playlist_runs SET data=? WHERE id=?", [json.dumps(data), run["id"]]
            )
        )

    data = run["data"]
    data.pop("history_source")
    data.pop("history_complete")
    save_history(data)
    page = admin.get(path)
    assert page.status_code == 200
    assert f"{data['history_count']} listens since" in page.text
    assert "from your listening history." in page.text
    assert "Only your most recently played albums" not in page.text
    assert 'value="publish"' in page.text and data["selected"][0]["title"] in page.text

    save_history({**data, "history_source": "navidrome", "history_complete": False})
    page = admin.get(path)
    assert page.status_code == 200
    assert "from Navidrome. Only your most recently played albums were read in time." in page.text


def test_default_creation_rules_and_manual_generation_publish_without_enabling_refreshes(
    world: DeliveryWorld, admin: Browser
) -> None:
    page = admin.get("playlists")
    fields = forms(page.text)["/shijhon/playlists"]
    assert "review_before_publishing" not in fields
    assert fields["refresh"] == "manual"
    assert 'name="enable"' not in page.text and 'name="cadence"' not in page.text
    assert page.text.index('name="review_before_publishing"') < page.text.index("Advanced settings")
    assert "Create and publish" in page.text
    assert "does not download audio" in page.text
    assert '<details class="form-more"><summary>Advanced settings</summary>' in page.text
    ident, first = create_mix(world, admin)
    service = world.services.playlists
    assert service

    async def saved() -> dict[str, Any]:
        owner = await connected_admin(service)
        mix = await service.repo.mix(ident, owner.user_id)
        native = await service.client.playlist(owner, mix["playlist_id"])
        assert [s["id"] for s in native["entry"]] == (await service.repo.runs(ident))[0]["data"][
            "native_ids"
        ]
        assert mix["published"] == fingerprint(native)
        assert not mix["enabled"]
        return mix

    before = world.server.call(saved)
    assert first["data"]["publish_after_generation"] is True
    assert first["data"]["intent"] == "create"
    page = admin.get(f"playlists/{ident}")
    assert "Ready in your music app" in page.text
    assert "<details><summary>Track and release details</summary>" in page.text
    assert 'value="generate">Generate and publish' in page.text
    edit = admin.submit(f"playlists/{ident}", {"name": "Changed discovery", "count": "2"})
    assert edit.status_code == 303, edit.text
    runs = world.server.call(lambda: service.repo.runs(ident))
    changed = wait_state(world, runs[0]["id"], ("published", "failed", "uncertain"))
    assert changed["state"] == "published", changed
    assert len(changed["data"]["native_ids"]) == 2
    assert changed["data"]["intent"] == "replace"
    assert world.server.call(saved)["playlist_id"] == before["playlist_id"]

    result = admin.post(f"playlists/{ident}/action", {"csrf": admin.csrf(), "action": "generate"})
    assert result.status_code == 303, result.text
    runs = world.server.call(lambda: service.repo.runs(ident))
    latest = wait_state(world, runs[0]["id"], ("published", "failed", "uncertain"))
    assert latest["state"] == "published", latest
    assert world.server.call(saved)["playlist_id"] == before["playlist_id"]


@pytest.mark.parametrize("cadence, interval", [("daily", 86400), ("weekly", 7 * 86400)])
def test_refreshes_require_explicit_choice_and_manual_generation_preserves_it(
    world: DeliveryWorld, admin: Browser, cadence: str, interval: int
) -> None:
    ident, _ = create_mix(world, admin)
    service = world.services.playlists
    assert service
    result = admin.submit(f"playlists/{ident}", {"refresh": cadence})
    assert result.status_code == 303, result.text
    run = world.server.call(lambda: service.repo.runs(ident))[0]
    assert wait_state(world, run["id"], ("published", "failed"))["state"] == "published"

    async def saved() -> dict[str, Any]:
        owner = await connected_admin(service)
        return await service.repo.mix(ident, owner.user_id)

    assert world.server.call(saved)["enabled"]
    assert admin.form(f"playlists/{ident}")["refresh"] == cadence
    assert time.time() + interval - 30 < world.server.call(saved)["due"]
    result = admin.post(f"playlists/{ident}/action", {"csrf": admin.csrf(), "action": "generate"})
    assert result.status_code == 303, result.text
    run = world.server.call(lambda: service.repo.runs(ident))[0]
    assert wait_state(world, run["id"], ("published", "failed"))["state"] == "published"
    assert world.server.call(saved)["enabled"]
    result = admin.post(f"playlists/{ident}/action", {"csrf": admin.csrf(), "action": "pause"})
    assert result.status_code == 303
    assert not world.server.call(saved)["enabled"]
    assert admin.form(f"playlists/{ident}")["refresh"] == "manual"


def test_opt_in_review_applies_to_rule_edits_and_manual_generation(
    world: DeliveryWorld, admin: Browser
) -> None:
    ident, first = create_mix(world, admin)
    service = world.services.playlists
    assert service
    result = admin.submit(f"playlists/{ident}", {"review_before_publishing": "true"})
    assert result.status_code == 303, result.text
    run = world.server.call(lambda: service.repo.runs(ident))[0]
    preview = wait_state(world, run["id"], ("preview", "failed"))
    assert preview["state"] == "preview", preview
    assert not preview["data"]["native_ids"]
    assert preview["data"]["baseline"]
    assert '<input name="review_before_publishing" type="checkbox" value="true" checked>' in (
        admin.get(f"playlists/{ident}").text
    )
    result = admin.post(
        f"playlists/{ident}/action",
        {"csrf": admin.csrf(), "action": "discard", "run": run["id"]},
    )
    assert result.status_code == 303, result.text
    result = admin.post(f"playlists/{ident}/action", {"csrf": admin.csrf(), "action": "generate"})
    assert result.status_code == 303, result.text
    latest = world.server.call(lambda: service.repo.runs(ident))[0]
    assert wait_state(world, latest["id"], ("preview", "failed"))["state"] == "preview"
    assert (world.server.call(lambda: service.repo.run(first["id"])))["state"] == "published"


@pytest.mark.parametrize("edit", [False, True])
def test_pre_upgrade_create_and_rule_forms_still_only_preview(
    world: DeliveryWorld, admin: Browser, edit: bool
) -> None:
    service = world.services.playlists
    assert service
    path = "playlists"
    if edit:

        async def legacy_mix() -> str:
            owner = await connected_admin(service)
            spec = Definition(count=3, max_per_artist=3, exclude_days=0, repeat_days=0)
            ident = await service.repo.create(owner.user_id, spec)
            await service.repo.store.execute(
                "UPDATE playlist_mixes SET definition=? WHERE id=?",
                [json.dumps(spec.model_dump(exclude={"review_before_publishing"})), ident],
            )
            return ident

        path = f"playlists/{world.server.call(legacy_mix)}"
    # These forms were opened before the new publication controls existed. In the
    # edit case, their definition version still matches the legacy stored definition.
    fields = admin.form(path)
    fields.pop("publication_mode", None)
    fields.pop("review_before_publishing", None)
    fields.pop("refresh", None)
    fields.update(
        name="Legacy preview request",
        count="3",
        max_per_artist="3",
        exclude_days="0",
        repeat_days="0",
    )
    before = world.placeholder_rows()
    result = admin.post(path, fields)
    assert result.status_code == 303, result.text
    ident = result.headers["location"].rsplit("/", 1)[1]
    run = world.server.call(lambda: service.repo.runs(ident))[0]
    preview = wait_state(world, run["id"], ("preview", "published", "failed", "uncertain"))
    assert preview["state"] == "preview", preview
    assert not preview["data"]["publish_after_generation"]
    assert not preview["data"]["native_ids"]
    assert not preview["data"]["intent"]
    assert world.placeholder_rows() == before

    async def saved() -> dict[str, Any]:
        owner = await connected_admin(service)
        return await service.repo.mix(ident, owner.user_id)

    mix = world.server.call(saved)
    assert not mix["playlist_id"] and not mix["enabled"]


def test_stale_generate_preview_button_keeps_preview_intent_after_rule_change(
    world: DeliveryWorld, admin: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    ident, first = create_mix(world, admin, review=True)
    service = world.services.playlists
    assert service
    # Generate is offered once the pending preview is out of the way.
    discarded = admin.post(
        f"playlists/{ident}/action",
        {"csrf": admin.csrf(), "action": "discard", "run": first["id"]},
    )
    assert discarded.status_code == 303
    # Keep tab A's actual button value while tab B changes to direct publication.
    page = admin.get(f"playlists/{ident}")
    button = re.search(
        r'<button[^>]* name="action" value="([^"]+)">Generate preview</button>', page.text
    )
    assert button, page.text
    stale_form = {"csrf": admin.csrf(), "action": button.group(1)}
    result = admin.submit(f"playlists/{ident}", {"review_before_publishing": ""})
    assert result.status_code == 303, result.text
    changed = world.server.call(lambda: service.repo.runs(ident))[0]
    assert wait_state(world, changed["id"], ("published", "failed"))["state"] == "published"
    before = world.placeholder_rows()
    original_call = service.client.call

    async def no_writes(c: Connection, method: str, params: Any = ()) -> dict[str, Any]:
        assert method not in ("createPlaylist", "updatePlaylist"), method
        return await original_call(c, method, params)

    monkeypatch.setattr(service.client, "call", no_writes)
    result = admin.post(f"playlists/{ident}/action", stale_form)
    assert result.status_code == 303, result.text
    run = world.server.call(lambda: service.repo.runs(ident))[0]
    preview = wait_state(world, run["id"], ("preview", "published", "failed", "uncertain"))
    assert preview["state"] == "preview", preview
    assert not preview["data"]["publish_after_generation"]
    assert not preview["data"]["definition"]["review_before_publishing"]
    assert not preview["data"]["native_ids"]
    assert world.placeholder_rows() == before


def test_only_a_known_refresh_schedule_can_be_submitted(
    world: DeliveryWorld, admin: Browser
) -> None:
    result = admin.submit("playlists", {"refresh": "hourly"})
    assert result.status_code == 200
    assert "Choose when to refresh the mix." in result.text


def frozen_run(
    world: DeliveryWorld,
    *,
    target: str = "",
    baseline: str = "",
    intent: str = "",
    provisional: str = "",
    ids: list[str] | None = None,
    release: CatalogRelease = RELEASE,
    song_index: int = 0,
) -> tuple[str, str]:
    service = world.services.playlists
    assert service

    async def prepare() -> tuple[str, str]:
        connected = await connected_admin(service)
        definition = Definition(count=1, unfamiliar_percent=100, repeat_days=0)
        mix = await service.repo.create(connected.user_id, definition)
        if target:
            await service.repo.store.execute(
                "UPDATE playlist_mixes SET playlist_id=?,published=? WHERE id=?",
                [target, baseline, mix],
            )
        song = release.tracks[song_index]
        selected = Track(
            id=f"sh.tr.demo.{song.ref.id}",
            artist=song.artist,
            title=song.title,
            album=release.title,
            duration=song.seconds,
            isrc=song.isrc or "",
            explicit=song.explicit,
            release=str(song.album),
            unfamiliar=True,
        )
        run = await service.repo.enqueue(mix)
        await service.repo.update(
            run,
            "preview",
            {
                "definition": definition.model_dump(),
                "selected": [selected.model_dump()],
                "releases": [
                    {
                        "ref": str(release.ref),
                        "fingerprint": release_fingerprint(release),
                        "title": release.title,
                        "artist": release.artist,
                        "tracks": len(release.tracks),
                    }
                ],
                "baseline": baseline,
                "native_ids": ids or [],
                "intent": intent,
                "provisional": provisional,
                "created_id": "",
                "history_count": 1,
                "history_from": int(time.time()) - 86400,
                "skipped": 0,
            },
        )
        return mix, run

    return world.server.call(prepare)


def publish_frozen(world: DeliveryWorld, run: str) -> dict[str, Any]:
    service = world.services.playlists
    assert service

    async def work() -> dict[str, Any]:
        row = await service.repo.run(run)
        await service.repo.update(run, "publishing", row["data"])
        await service.process(run)
        return await service.repo.run(run)

    return world.server.call(work)


def test_uncertain_creation_recovers_once_without_regenerating(
    world: DeliveryWorld, admin: Browser
) -> None:
    service = world.services.playlists
    assert service

    async def create() -> tuple[str, str]:
        connected = await connected_admin(service)
        song = SONGS[0]
        assert world.services.commits
        mapping = await world.services.commits.natives({f"sh.tr.demo.{song.ref.id}"})
        native = mapping[f"sh.tr.demo.{song.ref.id}"]
        name = "Shijhon preparing invented-unique-intent"
        playlist = (
            await service.client.call(
                connected, "createPlaylist", [("name", name), ("songId", native)]
            )
        )["playlist"]
        return native, playlist["id"]

    native, target = world.server.call(create)
    mix, run = frozen_run(
        world, intent="create", provisional="Shijhon preparing invented-unique-intent", ids=[native]
    )
    result = publish_frozen(world, run)
    assert result["state"] == "published", result
    connected = world.server.call(lambda: connected_admin(service))
    saved = world.server.call(lambda: service.repo.mix(mix, connected.user_id))
    assert saved["playlist_id"] == target
    # Another attempt cannot republish a completed run.
    world.server.call(lambda: service.process(run))
    assert world.server.call(lambda: service.repo.run(run))["state"] == "published"


def test_ambiguous_create_with_no_match_never_creates_another(
    world: DeliveryWorld, admin: Browser
) -> None:
    _, run = frozen_run(
        world,
        intent="create",
        provisional="Shijhon preparing absent-intent",
        ids=["missing-native"],
    )
    result = publish_frozen(world, run)
    assert result["state"] == "uncertain"
    assert "no second playlist" in result["error"]


def test_external_playlist_edit_is_preserved(world: DeliveryWorld, admin: Browser) -> None:
    service = world.services.playlists
    assert service

    async def create() -> tuple[str, str]:
        connected = await connected_admin(service)
        playlist = (
            await service.client.call(connected, "createPlaylist", [("name", "User edits")])
        )["playlist"]
        before = fingerprint(await service.client.playlist(connected, playlist["id"]))
        await service.client.call(
            connected,
            "updatePlaylist",
            [("playlistId", playlist["id"]), ("comment", "Keep my edit")],
        )
        return playlist["id"], before

    target, baseline = world.server.call(create)
    _, run = frozen_run(world, target=target, baseline=baseline)
    result = publish_frozen(world, run)
    assert result["state"] == "failed"
    assert "changed after" in result["error"]
    connected = world.server.call(lambda: connected_admin(service))
    saved = world.server.call(lambda: service.client.playlist(connected, target))
    assert saved["comment"] == "Keep my edit"
    assert not saved.get("entry", [])


def test_fresh_identity_guard_rejects_recreated_or_invalid_owner(
    world: DeliveryWorld, admin: Browser
) -> None:
    service = world.services.playlists
    assert service

    async def check() -> None:
        connected = await connected_admin(service)
        with pytest.raises(PlaylistError):
            await service.client.validate(
                connected.model_copy(update={"user_id": "deleted-owner-id"})
            )
        with pytest.raises(PlaylistError):
            await service.client.validate(
                connected.model_copy(update={"token": SecretStr("invalid-token")})
            )

    world.server.call(check)


def test_scheduled_refresh_reuses_playlist_id_and_coalesces_missed_intervals(
    world: DeliveryWorld, admin: Browser
) -> None:
    mix_id, run_id = frozen_run(world)
    first = publish_frozen(world, run_id)
    assert first["state"] == "published", first
    service = world.services.playlists
    assert service

    async def due() -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
        connection = await connected_admin(service)
        before = await service.repo.mix(mix_id, connection.user_id)
        await service.repo.store.execute(
            "UPDATE playlist_mixes SET enabled=1,due=? WHERE id=?",
            [time.time() - 30 * 86400, mix_id],
        )
        await service.tick()
        after = await service.repo.mix(mix_id, connection.user_id)
        runs = await service.repo.runs(mix_id)
        await service.repo.store.execute("UPDATE playlist_mixes SET enabled=0 WHERE id=?", [mix_id])
        return before["playlist_id"], after, runs

    before, after, runs = world.server.call(due)
    assert after["playlist_id"] == before
    assert len(runs) == 2
    assert runs[0]["automatic"] == 1 and runs[0]["state"] == "published", runs
    assert after["due"] > time.time()


def test_recreated_username_cannot_read_previous_owner_history(
    world: DeliveryWorld, admin: Browser
) -> None:
    service = world.services.playlists
    assert service

    async def prepare() -> str:
        native = await service.client.login("helper", "invented-helper-password", "127.0.0.1")
        old = Connection(
            user_id="old-helper-id",
            username="helper",
            token=SecretStr("old-token"),
            salt=SecretStr("old-salt"),
            history_user="private-old-history",
            history_key=SecretStr("key"),
        )
        await service.repo.connect(old)
        mix = await service.repo.create(old.user_id, Definition(name="Private old mix"))
        assert native["id"] != old.user_id
        return mix

    mix = world.server.call(prepare)
    browser = Browser(world.server.base_url)
    try:
        assert browser.sign_in("helper", "invented-helper-password").status_code == 303
        assert "private-old-history" not in browser.get("playlists").text
        assert "Private old mix" not in browser.get(f"playlists/{mix}").text
        assert browser.post("playlists/forget", {"csrf": browser.csrf()}).status_code == 303
        assert world.server.call(lambda: service.repo.connection("old-helper-id")) is not None
        # Forgetting the settings forgets the saved sign-in: a new sign-in saves one.
        assert "Sign in again to make playlists here" in browser.get("playlists").text
        assert browser.sign_in("helper", "invented-helper-password", again=True).status_code == 303
        connected = browser.submit(
            "playlists",
            {
                "history_user": "new-helper-history",
                "history_key": HISTORY_KEY,
                "history_source": "manual",
                **LASTFM_SOURCES,
            },
            "playlists/connection",
        )
        assert connected.status_code == 303, connected.text
        assert "private-old-history" not in browser.get("playlists").text
        assert "new-helper-history" in browser.get("playlists").text
        assert world.server.call(lambda: service.repo.connection("old-helper-id")) is not None
    finally:
        browser.close()
        world.server.call(
            lambda: service.repo.store.execute(
                "DELETE FROM playlist_owners WHERE username='helper'"
            )
        )


def test_changed_release_between_preflight_and_write_is_refused(
    world: DeliveryWorld, admin: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = world.services.playlists
    assert service and isinstance(service.catalog, CachedCatalog)
    catalog = service.catalog
    original = release_from_data(fixture("album-anniversary-standard")["body"])
    extra = dataclasses.replace(
        original.tracks[0],
        ref=CatalogRef("demo", "999999001"),
        title="Unreviewed extra recording",
        number=99,
    )
    changed = dataclasses.replace(original, tracks=(*original.tracks, extra))
    original_album = catalog.inner.album
    cached_album = catalog.album
    calls = 0

    async def changing_album(ident: str) -> CatalogRelease:
        nonlocal calls
        if ident == original.ref.id:
            calls += 1
            return original if calls == 1 else changed
        return await original_album(ident)

    cached_album.cache_clear()  # type: ignore[attr-defined]
    monkeypatch.setattr(catalog.inner, "album", changing_album)
    monkeypatch.setattr(catalog, "album", changing_album)
    before = world.placeholder_rows()
    _, run = frozen_run(world, release=original)
    try:
        result = publish_frozen(world, run)
        assert result["state"] == "failed", result
        assert calls >= 2
        assert world.placeholder_rows() == before
    finally:
        monkeypatch.setattr(catalog.inner, "album", original_album)
        monkeypatch.setattr(catalog, "album", cached_album)
        cached_album.cache_clear()  # type: ignore[attr-defined]
    # The task-local guard is reset: a normal commit still works after the refusal.
    world.materialize(original)
    assert world.placeholder_rows() == before + len(original.tracks)


def test_api_destination_change_does_not_reuse_previous_key(
    world: DeliveryWorld, admin: Browser
) -> None:
    service = world.services.playlists
    assert service
    response = admin.submit(
        "playlists",
        {
            "backend": "api",
            "endpoint": "https://first.invalid/v1",
            "model": "invented-model",
            "api_key": "invented-api-secret",
        },
        "playlists/connection",
    )
    assert response.status_code == 303
    response = admin.submit(
        "playlists",
        {
            "backend": "api",
            "endpoint": "https://second.invalid/v1",
            "model": "invented-model",
            "api_key": "",
        },
        "playlists/connection",
    )
    assert response.status_code == 303
    connected = world.server.call(lambda: connected_admin(service))
    assert not connected.api_key.get_secret_value()
    assert "invented-api-secret" not in admin.get("playlists").text
    assert (
        admin.submit(
            "playlists", {"backend": "none", "endpoint": "", "model": ""}, "playlists/connection"
        ).status_code
        == 303
    )


@pytest.mark.parametrize("backend", ["none", "codex", "claude"])
def test_connection_ignores_fields_unused_by_backend(
    world: DeliveryWorld, admin: Browser, backend: str
) -> None:
    service = world.services.playlists
    assert service
    try:
        response = admin.submit(
            "playlists",
            {
                "backend": backend,
                "endpoint": "invalid stale URL with credentials",
                "model": "invented-model",
                "api_key": "unused-secret",
            },
            "playlists/connection",
        )
        assert response.status_code == 303, response.text
        owner = world.server.call(lambda: connected_admin(service))
        assert owner.endpoint == ""
        assert not owner.api_key.get_secret_value()
        assert owner.model == ("" if backend == "none" else "invented-model")
        assert definition({"name": "Invented", "brief": "stale brief"}).brief == ""
    finally:
        assert (
            admin.submit("playlists", {"backend": "none"}, "playlists/connection").status_code
            == 303
        )


def test_native_history_key_connection(navidrome_factory: NavidromeFactory, tmp_path: Path) -> None:
    # Enable only the local link route. No metadata agents, account linking or
    # listening requests run against the external service.
    nd = navidrome_factory(
        {
            "ND_ENABLEEXTERNALSERVICES": "true",
            "ND_AGENTS": "",
            "ND_LASTFM_ENABLED": "true",
            "ND_LASTFM_APIKEY": HISTORY_KEY,
            "ND_LASTFM_SECRET": "invented-application-secret",
            "ND_DEEZER_ENABLED": "false",
            "ND_LISTENBRAINZ_ENABLED": "false",
        }
    )
    # A person who is no administrator: Navidrome's key is read for them with Shijhon's
    # service account, since it is the installation's.
    nd.create_user("listener", "invented-listener-password")
    with delivery_world(nd, tmp_path, catalog=Replay().catalog()) as w:
        service = w.services.playlists
        assert service
        browser = Browser(w.server.base_url)

        async def listener() -> Connection:
            native = await service.client.login("listener", "invented-listener-password", "::1")
            found = await service.repo.connection(native["id"])
            assert found
            return found

        try:
            assert browser.sign_in("listener", "invented-listener-password").status_code == 303
            page = browser.get("playlists")
            assert 'value="navidrome" selected' in page.text
            assert 'name="password"' not in page.text
            response = browser.submit(
                "playlists",
                {"history_user": "invented-history", **LASTFM_SOURCES},
                "playlists/connection",
            )
            assert response.status_code == 303, response.text
            owner = w.server.call(listener)
            assert owner.history_key.get_secret_value() == HISTORY_KEY
            assert owner.history_source == "navidrome"
            assert nd.login("listener", "invented-listener-password")["token"] not in owner.stored()
            assert "linkToken" not in owner.stored()
            assert (
                browser.submit(
                    "playlists", {"history_key": "unused-manual-key"}, "playlists/connection"
                ).status_code
                == 303
            )
            assert w.server.call(listener).history_key == owner.history_key
            refused = browser.submit(
                "playlists", {"history_source": "manual"}, "playlists/connection"
            )
            assert "Enter a Last.fm API key" in refused.text
            assert 'value="manual" selected' in refused.text
            assert (
                browser.submit(
                    "playlists",
                    {"history_source": "manual", "history_key": "invented-manual-key"},
                    "playlists/connection",
                ).status_code
                == 303
            )
            assert w.server.call(listener).history_source == "manual"
            # Back to Navidrome's key, without a password.
            assert (
                browser.submit(
                    "playlists", {"history_source": "navidrome"}, "playlists/connection"
                ).status_code
                == 303
            )
            back = w.server.call(listener)
            assert back.history_source == "navidrome"
            assert back.history_key.get_secret_value() == HISTORY_KEY

            def history() -> tuple[str, str, str]:
                saved = w.server.call(listener)
                return (
                    saved.history_source,
                    saved.history_user,
                    saved.history_key.get_secret_value(),
                )

            def save(changes: dict[str, str]) -> None:
                answer = browser.submit("playlists", changes, "playlists/connection")
                assert answer.status_code == 303, answer.text

            # Another history source and a blank username; Navidrome's key stays.
            save({"history_user": "", **FREE_SOURCES})
            assert history() == ("navidrome", "", HISTORY_KEY)
            # A switch to an API key, with the username blank and no key entered, carries
            # Navidrome's key over to neither source: no key is kept.
            save({"history_source": "manual"})
            assert history() == ("manual", "", "")
            save({"history_source": "navidrome", "history_user": "invented-history"})
            assert history() == ("navidrome", "invented-history", HISTORY_KEY)
            save(
                {"history_source": "manual", "history_user": "", "history_key": "", **FREE_SOURCES}
            )
            assert history() == ("manual", "", "")
            save({"history_source": "navidrome", "history_user": "invented-history"})
            assert all(
                HISTORY_KEY not in r.text
                and "invented-manual-key" not in r.text
                and "invented-listener-password" not in r.text
                for r in browser.seen
            )
            # Reading the application key has linked no account.
            assert nd.native("GET", "lastfm/link").json()["status"] is False
            jwt = nd.login("listener", "invented-listener-password")["token"]
            linked = httpx.get(
                f"{nd.base_url}/api/lastfm/link",
                headers={"x-nd-authorization": f"Bearer {jwt}"},
                timeout=10,
            ).json()
            assert linked["status"] is False
            page = browser.get("playlists")
            assert "; script-src 'self'" in page.headers["content-security-policy"]
            assert "; connect-src 'self'" in page.headers["content-security-policy"]

            # Navidrome turns Last.fm off. A changed username needs the key read now, so it
            # is not saved; saving unchanged settings keeps the key they have.
            nd.restart({"ND_LASTFM_ENABLED": "false"})
            refused = browser.submit(
                "playlists", {"history_user": "another-history"}, "playlists/connection"
            )
            assert "key is unavailable" in refused.text
            kept = w.server.call(listener)
            assert kept.history_user == "invented-history"
            assert kept.history_key.get_secret_value() == HISTORY_KEY
            assert browser.submit("playlists", {}, "playlists/connection").status_code == 303
            kept = w.server.call(listener)
            assert kept.history_user == "invented-history"
            assert kept.history_key.get_secret_value() == HISTORY_KEY
            # Turning history off keeps the key saved from Navidrome; a switch to an API key
            # with none entered keeps none, also while Navidrome can't give its key.
            save({"history_user": "", **FREE_SOURCES})
            assert history() == ("navidrome", "", HISTORY_KEY)
            save({"history_source": "manual"})
            assert history() == ("manual", "", "")
            assert all(HISTORY_KEY not in r.text for r in browser.seen)
        finally:
            browser.close()


def test_one_sign_in_serves_playlists_and_downloads_across_a_password_change(
    world: DeliveryWorld,
) -> None:
    """After the dashboard sign-in no page asks for the Navidrome password: Playlists and
    Downloads use the saved sign-in. A password changed in Navidrome stops it, and one new
    sign-in renews both (Downloads at its next Prepare: a page load saves nothing). A
    disconnect of downloads stays until **Connect downloads**, and works on a copy Navidrome
    refuses; forgetting the playlist settings forgets the saved sign-in until the next
    sign-in."""
    nd = world.nd
    first_password, second_password = "invented-first-password", "invented-second-password"
    user_id = nd.create_user("changer", first_password)
    service, downloads = world.services.playlists, world.services.downloads
    assert service and downloads
    browser = Browser(world.server.base_url)

    def saved() -> tuple[str, str]:
        """The salted tokens saved for Playlists and for Downloads ("" for none)."""

        async def read() -> tuple[str, str]:
            assert service and downloads
            connection = await service.repo.connection(user_id)
            row = await downloads.repo.owner(user_id)
            stored = (
                json.loads(row["authorization"])["token"] if row and row["authorization"] else ""
            )
            return (connection.token.get_secret_value() if connection else "", stored)

        return world.server.call(read)

    def page(path: str) -> str:
        response = browser.get(path)
        assert response.status_code == 200, response.text
        assert 'name="password"' not in response.text
        return response.text

    def sign_in_link(target: str) -> str:
        return f'href="{PATH}/sign-in?reauth=1&amp;next={PATH}/{target}"'

    def prepare() -> httpx.Response:
        return browser.post("downloads/prepare", {"csrf": browser.csrf(), "playlist": playlist})

    try:
        assert browser.sign_in("changer", first_password).status_code == 303
        assert "Connected as changer with your sign-in." in page("playlists")
        connection = browser.submit("playlists", {"history_user": ""}, "playlists/connection")
        assert connection.status_code == 303, connection.text
        own = nd.client("changer", first_password)
        try:
            playlist = own.request("createPlaylist", {"name": "Changer's own"}).json()[
                "subsonic-response"
            ]["playlist"]["id"]
        finally:
            own.close()
        shown = page("downloads")
        assert "Connected as changer" in shown and "Prepare a playlist" in shown
        assert "Disconnect downloads" not in shown  # (nothing saved yet)
        first, prepared = saved()
        assert first and prepared == ""  # a page load saves nothing
        assert prepare().status_code == 303
        assert saved() == (first, first)

        # The password changes in Navidrome: the saved sign-in no longer works.
        account = nd.native("GET", f"user/{user_id}").json()
        nd.native("PUT", f"user/{user_id}", json={**account, "password": second_password})
        assert nd.login("changer", second_password)["id"] == user_id
        shown = page("downloads")
        # Refused once, which Navidrome's login limit would also do: "try again shortly,
        # or sign in again after a password change", with the link.
        assert REFUSED_FOR_NOW in shown and sign_in_link("downloads") in shown
        assert "Connect downloads</button>" not in shown
        assert "Disconnect downloads" in shown  # (a refused copy can be deleted)
        refused = browser.submit("playlists", {"history_user": ""}, "playlists/connection")
        assert REFUSED_FOR_NOW in refused.text and sign_in_link("playlists") in refused.text
        assert saved() == (first, first)

        # One new sign-in renews both, and nothing else asks for the password.
        assert (
            "Sign in again to continue."
            in browser.get(f"sign-in?reauth=1&next={PATH}/downloads").text
        )
        signed_in = browser.sign_in(
            "changer", second_password, next=f"{PATH}/downloads", again=True
        )
        assert signed_in.headers["location"] == f"{PATH}/downloads"
        shown = page("downloads")
        assert "Connected as changer" in shown and REFUSED_FOR_NOW not in shown
        renewed, prepared = saved()
        assert renewed != first and prepared == first  # (a page load saves nothing)
        assert prepare().status_code == 303
        assert saved() == (renewed, renewed)
        connection = browser.submit("playlists", {"history_user": ""}, "playlists/connection")
        assert connection.status_code == 303, connection.text

        # A disconnect outlasts a sign-in; Connect downloads ends it without a password.
        settle(world, user_id)
        assert browser.post("downloads/disconnect", {"csrf": browser.csrf()}).status_code == 303
        assert browser.sign_in("changer", second_password, again=True).status_code == 303
        shown = page("downloads")
        assert "Not connected" in shown and "Connect downloads</button>" in shown
        assert saved()[1] == ""
        assert browser.post("downloads/connection", {"csrf": browser.csrf()}).status_code == 303
        assert "Connected as changer" in page("downloads")
        assert saved()[1] == saved()[0]

        # Forgetting the playlist settings forgets the saved sign-in, for both pages.
        assert browser.post("playlists/forget", {"csrf": browser.csrf()}).status_code == 303
        assert saved() == ("", "")
        shown = page("playlists")
        assert "Sign in again to make playlists here" in shown
        assert sign_in_link("playlists") in shown
        assert "Connect downloads</button>" in page("downloads")
        missing = browser.post("downloads/connection", {"csrf": browser.csrf()})
        assert NO_SAVED_SIGN_IN in missing.text and sign_in_link("downloads") in missing.text
        assert browser.sign_in("changer", second_password, again=True).status_code == 303
        assert "Connected as changer with your sign-in." in page("playlists")
        assert "Connect downloads</button>" in page("downloads")  # the disconnect stays
        assert browser.post("downloads/connection", {"csrf": browser.csrf()}).status_code == 303
        assert "Connected as changer" in page("downloads")

        # Neither password is shown or stored; only salted tokens are kept.
        assert all(
            first_password not in r.text and second_password not in r.text for r in browser.seen
        )
        rows = world.server.call(
            lambda: service.repo.store.fetchall(
                "SELECT o.connection, a.authorization FROM playlist_owners o"
                " JOIN audio_owners a ON a.id = o.id WHERE o.id = ?",
                [user_id],
            )
        )
        assert len(rows) == 1
        assert all(
            password not in str(value)
            for value in tuple(rows[0])
            for password in (first_password, second_password)
        )
    finally:
        browser.close()


def settle(world: DeliveryWorld, owner: str) -> None:
    """Wait until no preparation of ``owner`` is queued, running or canceling."""
    downloads = world.services.downloads
    assert downloads

    async def wait() -> None:
        assert downloads
        with anyio.fail_after(30):
            while await downloads.repo.store.fetchone(
                "SELECT 1 FROM audio_batches WHERE owner=?"
                " AND state IN ('queued','running','canceling')",
                [owner],
            ):
                wake = downloads.wake
                with anyio.move_on_after(0.05):
                    await wake.wait()

    world.server.call(wait)


def test_a_password_change_ends_older_dashboard_sessions_at_the_next_sign_in(
    world: DeliveryWorld,
) -> None:
    """A person changes the Navidrome password because they no longer trust a browser that
    is still signed in here. A sign-in with the same password elsewhere leaves that browser
    signed in. The first sign-in with the new password, in another browser, shows
    Navidrome's higher token epoch and ends the older browser's session with the saved
    sign-in's renewal: before and after the other browser renews Downloads, the older one
    can't show or prepare Downloads or change its playlist settings, and has to sign in
    again with the new password. Sessions signed in with that password stay."""
    nd = world.nd
    old_password, new_password = "invented-trusted-once", "invented-trusted-now"
    user_id = nd.create_user("two-browsers", old_password)
    downloads, playlists = world.services.downloads, world.services.playlists
    assert downloads and playlists
    older, newer = Browser(world.server.base_url), Browser(world.server.base_url)

    def copy() -> str:
        async def read() -> str:
            assert downloads
            row = await downloads.repo.owner(user_id)
            return json.loads(row["authorization"])["token"] if row and row["authorization"] else ""

        return world.server.call(read)

    def signed_out(response: httpx.Response) -> bool:
        return response.status_code == 303 and "/sign-in" in response.headers["location"]

    try:
        assert older.sign_in("two-browsers", old_password).status_code == 303
        own = nd.client("two-browsers", old_password)
        try:
            playlist = own.request("createPlaylist", {"name": "Two browsers"}).json()[
                "subsonic-response"
            ]["playlist"]["id"]
        finally:
            own.close()

        def prepare(browser: Browser, csrf: str = "") -> httpx.Response:
            return browser.post(
                "downloads/prepare", {"csrf": csrf or browser.csrf(), "playlist": playlist}
            )

        assert prepare(older).status_code == 303
        stale = copy()
        assert stale
        settle(world, user_id)
        # The same password in another browser: both stay signed in.
        assert newer.sign_in("two-browsers", old_password).status_code == 303
        assert older.get("downloads").status_code == 200
        form = older.csrf()

        account = nd.native("GET", f"user/{user_id}").json()
        nd.native("PUT", f"user/{user_id}", json={**account, "password": new_password})
        # Until a sign-in shows the change, the older browser stays signed in, with a copy
        # Navidrome refuses.
        assert REFUSED_FOR_NOW in older.get("downloads").text
        assert newer.sign_in("two-browsers", new_password, again=True).status_code == 303
        saved = world.server.call(lambda: playlists.repo.connection(user_id))
        assert saved is not None and saved.epoch == 1

        def refused_everything() -> None:
            assert signed_out(older.get("downloads"))
            assert signed_out(older.get("playlists"))
            assert signed_out(prepare(older, form))
            changed = older.post(
                "playlists/connection",
                {
                    "csrf": form,
                    "history_user": "invented-older-history",
                    "history_source": "navidrome",
                },
            )
            assert signed_out(changed)
            kept = world.server.call(lambda: playlists.repo.connection(user_id))
            assert kept is not None and not kept.history_user

        refused_everything()
        assert copy() == stale
        # The browser that signed in with the new password renews Downloads; the older
        # one still gets nothing of it.
        assert "Connected as two-browsers" in newer.get("downloads").text
        assert prepare(newer).status_code == 303
        assert copy() == saved.token.get_secret_value() != stale
        refused_everything()
        # The older browser signs in again with the new password; the newer stays.
        assert older.sign_in("two-browsers", new_password).status_code == 303
        assert "Connected as two-browsers" in older.get("downloads").text
        assert "Connected as two-browsers" in newer.get("downloads").text
    finally:
        older.close()
        newer.close()


class Gate:
    """Holds the first call of a wrapped coroutine function that ``when`` picks, on the
    served app's own loop, once that call has returned, while the test does something else;
    then lets it go on (``release``)."""

    def __init__(self, world: DeliveryWorld, when: Callable[..., bool]) -> None:
        self.world, self.when, self.armed = world, when, True

        async def events() -> tuple[anyio.Event, anyio.Event]:
            return anyio.Event(), anyio.Event()

        self.reached, self.released = world.server.call(events)

    def wrap(self, original: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        async def gated(*args: Any, **kwargs: Any) -> Any:
            value = await original(*args, **kwargs)
            if self.armed and self.when(*args, **kwargs):
                self.armed = False
                self.reached.set()
                await self.released.wait()
            return value

        return gated

    def wait(self) -> None:
        async def wait() -> None:
            with anyio.fail_after(30):
                await self.reached.wait()

        self.world.server.call(wait)

    def release(self) -> None:
        async def release() -> None:
            self.released.set()

        self.world.server.call(release)


def change_password(nd: Any, user_id: str, password: str) -> None:
    """An administrator's reset in Navidrome (it raises the account's token epoch)."""
    account = nd.native("GET", f"user/{user_id}").json()
    nd.native("PUT", f"user/{user_id}", json={**account, "password": password})


def signed_out(response: httpx.Response) -> bool:
    return response.status_code == 303 and "/sign-in" in response.headers["location"]


@pytest.mark.parametrize("winner", ["dashboard", "agent"])
@pytest.mark.parametrize("stall", ["answered", "epoch read"])
def test_a_sign_in_overtaken_by_a_password_change_saves_nothing_and_makes_no_session(
    world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch, winner: str, stall: str
) -> None:
    """A sign-in with the old password stalls after Navidrome accepted it (``answered``),
    or also after it read the account's recorded token epoch (``epoch read``). The password
    is reset in Navidrome, and a sign-in with the new password on the dashboard, or while
    connecting an agent, saves the higher epoch and ends the account's dashboard sessions.
    The stalled sign-in then saves nothing and makes no session: Navidrome refuses the
    session token it gave (its epoch is no longer the account's), or the recorded epoch is
    higher than its own. The newer saved sign-in and epoch stay, so a later sign-in with the
    new password ends no session of the new password."""
    nd, playlists = world.nd, world.services.playlists
    assert playlists
    name = f"overtaken-{winner}-{stall.replace(' ', '-')}"
    old_password, new_password = "invented-overtaken-old", "invented-overtaken-new"
    user_id = nd.create_user(name, old_password)
    older, stalled, newer, later = (Browser(world.server.base_url) for _ in range(4))
    try:
        assert older.sign_in(name, old_password).status_code == 303
        first = world.server.call(lambda: playlists.repo.connection(user_id))
        assert first is not None and first.epoch == 0
        if stall == "answered":
            gate = Gate(world, lambda http, url, user, password, *a, **k: password == old_password)
            monkeypatch.setattr(signin_pages, "navidrome_login", gate.wrap(navidrome_login))
        else:
            gate = Gate(world, lambda store, user: user == user_id)
            monkeypatch.setattr(dashboard_auth, "recorded_epoch", gate.wrap(recorded_epoch))
        with ThreadPoolExecutor(1) as pool:
            overtaken = pool.submit(stalled.sign_in, name, old_password)
            gate.wait()
            change_password(nd, user_id, new_password)
            if winner == "dashboard":
                assert newer.sign_in(name, new_password).status_code == 303
            else:
                with httpx.Client(timeout=60) as http:
                    consent_page(
                        http, world.server.base_url, name, new_password, "status", "Winner"
                    )
            gate.release()
            response = overtaken.result(timeout=60)
        assert response.status_code == 409 and SUPERSEDED in html.unescape(response.text)
        assert SESSION_COOKIE not in stalled.http.cookies
        saved = world.server.call(lambda: playlists.repo.connection(user_id))
        assert saved is not None and saved.epoch == 1
        assert saved.token.get_secret_value() != first.token.get_secret_value()
        kept = world.server.call(lambda: recorded_epoch(playlists.repo.store, user_id))
        assert kept == 1
        assert signed_out(older.get("downloads")) and signed_out(stalled.get("downloads"))
        if winner == "dashboard":
            assert later.sign_in(name, new_password).status_code == 303
            assert newer.get("downloads").status_code == 200
    finally:
        for browser in (older, stalled, newer, later):
            browser.close()


@pytest.mark.parametrize("form", ["playlists", "downloads"])
def test_a_request_admitted_before_a_password_change_takes_up_nothing_of_the_newer_sign_in(
    world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    """The browser signed in with the old password sends a form, which is admitted (its
    session and form token check out) and then waits. Meanwhile the password is reset and
    another browser signs in with the new one, which ends the older browser's session and
    saves the newer sign-in. The admitted request then reads that newer sign-in, finds its
    session ended, and is sent to sign in: it saves no Last.fm settings with it, and
    Downloads don't take it up."""
    nd = world.nd
    downloads, playlists = world.services.downloads, world.services.playlists
    assert downloads and playlists
    name = f"admitted-{form}"
    old_password, new_password = "invented-admitted-old", "invented-admitted-new"
    user_id = nd.create_user(name, old_password)
    older, newer = Browser(world.server.base_url), Browser(world.server.base_url)

    def copy() -> str:
        async def read() -> str:
            assert downloads
            row = await downloads.repo.owner(user_id)
            return json.loads(row["authorization"])["token"] if row and row["authorization"] else ""

        return world.server.call(read)

    try:
        assert older.sign_in(name, old_password).status_code == 303
        own = nd.client(name, old_password)
        try:
            playlist = own.request("createPlaylist", {"name": "Admitted"}).json()[
                "subsonic-response"
            ]["playlist"]["id"]
        finally:
            own.close()
        token = older.csrf()
        if form == "downloads":
            assert older.post("downloads/prepare", {"csrf": token, "playlist": playlist})
            settle(world, user_id)
        stale = copy()
        gate = Gate(world, lambda dashboard, request, *a, **k: f"/{form}/" in request.url.path)
        original = dashboard_app.Dashboard._checked_form
        monkeypatch.setattr(dashboard_app.Dashboard, "_checked_form", gate.wrap(original))
        with ThreadPoolExecutor(1) as pool:
            if form == "playlists":
                fields = {
                    "csrf": token,
                    "history_source": "manual",
                    "history_user": "invented-admitted-history",
                    "history_key": "invented-admitted-key",
                }
                admitted = pool.submit(older.post, "playlists/connection", fields)
            else:
                fields = {"csrf": token, "playlist": playlist}
                admitted = pool.submit(older.post, "downloads/prepare", fields)
            gate.wait()
            change_password(nd, user_id, new_password)
            assert newer.sign_in(name, new_password).status_code == 303
            gate.release()
            response = admitted.result(timeout=60)
        assert signed_out(response)
        saved = world.server.call(lambda: playlists.repo.connection(user_id))
        assert saved is not None and saved.epoch == 1 and not saved.history_user
        assert copy() == stale
        batches = world.server.call(lambda: downloads.repo.batches(user_id))
        assert len(batches) == (1 if form == "downloads" else 0)
    finally:
        older.close()
        newer.close()


def test_disabled_native_history_key_keeps_existing_connection(
    world: DeliveryWorld, admin: Browser
) -> None:
    service = world.services.playlists
    assert service
    before = world.server.call(lambda: connected_admin(service)).stored()
    response = admin.submit("playlists", {"history_source": "navidrome"}, "playlists/connection")
    assert "key is unavailable" in response.text
    assert 'value="navidrome" selected' in response.text
    assert world.server.call(lambda: connected_admin(service)).stored() == before


def test_lost_create_response_reconciles_saved_intent_without_duplicate(
    world: DeliveryWorld, admin: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = world.services.playlists
    assert service
    original_call = service.client.call
    creations = 0

    async def lose_response(c: Connection, method: str, params: Any = ()) -> dict[str, Any]:
        nonlocal creations
        reply = await original_call(c, method, params)
        if method == "createPlaylist":
            creations += 1
            raise PlaylistError("Synthetic response lost after native creation")
        return reply

    monkeypatch.setattr(service.client, "call", lose_response)
    _, run = frozen_run(world)
    interrupted = publish_frozen(world, run)
    assert interrupted["state"] == "uncertain", interrupted
    assert interrupted["data"]["intent"] == "create"
    monkeypatch.setattr(service.client, "call", original_call)
    resumed = publish_frozen(world, run)
    assert resumed["state"] == "published", resumed
    assert creations == 1
    assert resumed["data"]["native_ids"] == interrupted["data"]["native_ids"]


def test_default_publication_retry_keeps_frozen_selection_and_pause(
    world: DeliveryWorld, admin: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = world.services.playlists
    assert service
    original_call = service.client.call
    creations = 0

    async def lose_response(c: Connection, method: str, params: Any = ()) -> dict[str, Any]:
        nonlocal creations
        result = await original_call(c, method, params)
        if method == "createPlaylist":
            creations += 1
            raise PlaylistError("The native creation response was lost.")
        return result

    monkeypatch.setattr(service.client, "call", lose_response)
    response = admin.submit(
        "playlists",
        {
            "name": "Interrupted direct publication",
            "count": "3",
            "max_per_artist": "3",
            "exclude_days": "0",
            "repeat_days": "0",
            "refresh": "weekly",
        },
    )
    assert response.status_code == 303, response.text
    ident = response.headers["location"].rsplit("/", 1)[1]
    run = world.server.call(lambda: service.repo.runs(ident))[0]
    interrupted = wait_state(world, run["id"], ("uncertain", "failed"))
    assert interrupted["state"] == "uncertain", interrupted
    assert interrupted["data"]["publish_after_generation"]
    assert interrupted["data"]["intent"] == "create"
    monkeypatch.setattr(service.client, "call", original_call)

    async def no_selection(c: Connection, mix: dict[str, Any]) -> dict[str, Any]:
        pytest.fail("Recovery must not choose new tracks")

    monkeypatch.setattr(service, "generate", no_selection)
    result = admin.post(f"playlists/{ident}/action", {"csrf": admin.csrf(), "action": "pause"})
    assert result.status_code == 303, result.text
    result = admin.post(
        f"playlists/{ident}/action",
        {"csrf": admin.csrf(), "action": "recheck", "run": run["id"]},
    )
    assert result.status_code == 303, result.text
    resumed = wait_state(world, run["id"], ("published", "failed", "uncertain"))
    assert resumed["state"] == "published", resumed
    assert creations == 1
    assert resumed["data"]["selected"] == interrupted["data"]["selected"]
    assert resumed["data"]["native_ids"] == interrupted["data"]["native_ids"]

    async def saved() -> dict[str, Any]:
        owner = await connected_admin(service)
        return await service.repo.mix(ident, owner.user_id)

    assert not world.server.call(saved)["enabled"]


def test_restore_plan_cannot_add_recordings_outside_preview(
    world: DeliveryWorld, admin: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = world.services.playlists
    assert service and isinstance(service.catalog, CachedCatalog)
    catalog = service.catalog
    full = release_from_data(fixture("album-ep-without-suffix")["body"])
    short = dataclasses.replace(full, tracks=full.tracks[:1], track_count=1)
    before = world.placeholder_rows()
    world.materialize(short)
    world.materialize(full)
    removal = world.server.call(lambda: world.services.engine.remove_release(str(full.ref)))
    assert removal.removed == len(full.tracks)
    assert world.placeholder_rows() == before
    original = catalog.inner.album

    async def current(ident: str) -> CatalogRelease:
        return short if ident == short.ref.id else await original(ident)

    monkeypatch.setattr(catalog.inner, "album", current)
    monkeypatch.setattr(catalog, "album", current)
    _, run = frozen_run(world, release=short)
    result = publish_frozen(world, run)
    assert result["state"] == "failed", result
    assert world.placeholder_rows() == before
    stored = world.server.call(lambda: world.services.engine.removed_record(str(full.ref)))
    assert stored is not None


def test_matching_publication_intent_still_checks_recording_identity(
    world: DeliveryWorld, admin: Browser
) -> None:
    service = world.services.playlists
    assert service and world.services.commits

    async def prepare_native() -> str:
        c = await connected_admin(service)
        mapping = await world.services.commits.natives({f"sh.tr.demo.{SONGS[0].ref.id}"})
        native = mapping[f"sh.tr.demo.{SONGS[0].ref.id}"]
        await service.client.call(
            c, "createPlaylist", [("name", "Shijhon preparing identity-proof"), ("songId", native)]
        )
        return native

    native = world.server.call(prepare_native)
    _, run = frozen_run(
        world, intent="create", provisional="Shijhon preparing identity-proof", ids=[native]
    )

    async def change_frozen() -> None:
        state = await service.repo.run(run)
        state["data"]["selected"][0].update({"explicit": False, "clean": True, "isrc": ""})
        await service.repo.update(run, "preview", state["data"])

    world.server.call(change_frozen)
    checked = publish_frozen(world, run)
    assert checked["state"] == "uncertain", checked
    assert "no longer the selected recording" in checked["error"]


@pytest.mark.parametrize("vanished", [False, True])
def test_publication_uses_existing_plan_or_falls_back_after_owned_files_vanish(
    navidrome_factory: NavidromeFactory, tmp_path: Path, vanished: bool
) -> None:
    nd = navidrome_factory()
    base = RELEASE
    alternate_ref = CatalogRef("demo", "alternatealbum")
    alternate = dataclasses.replace(
        base,
        ref=alternate_ref,
        tracks=tuple(
            dataclasses.replace(
                t, ref=CatalogRef("demo", f"alternate{t.ref.id}"), album=alternate_ref
            )
            for t in base.tracks
        ),
    )
    owned = Album(
        base.artist,
        base.title,
        tuple(
            OwnedTrack(t.title, t.number, t.disc, seconds=t.seconds, isrc=t.isrc)
            for t in base.tracks[:2]
        ),
        release_date=base.release_date,
        recording_date=base.release_date,
        extra={"itunesadvisory": ["1"]},
    )
    write_album(nd.music, owned)
    nd.scan()
    album_id = nd.client().ok("getAlbumList2", {"type": "newest"})["albumList2"]["album"][0]["id"]
    before = nd.client().ok("getAlbum", {"id": album_id})["album"]["song"]
    files = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in nd.music.rglob("*.flac")}
    catalog = Replay().catalog()

    async def search(term: str, limit: int = 20) -> SearchResults:
        return SearchResults(albums=(base,), songs=alternate.tracks)

    async def album(ident: str) -> CatalogRelease:
        return alternate if ident == alternate_ref.id else base

    async def song(ident: str) -> Any:
        return next(t for r in (base, alternate) for t in r.tracks if t.ref.id == ident)

    catalog.search, catalog.album, catalog.song = search, album, song  # type: ignore[method-assign]
    with delivery_world(
        nd,
        tmp_path,
        catalog=catalog,
        fill={"enabled": True},  # (albums are completed only when used)
    ) as w:
        service, fills = w.services.playlists, w.services.fills
        assert service and fills
        decision = w.server.call(lambda: fills.fill(album_id))
        assert decision and decision.release and decision.outcome == "deferred"
        browser = Browser(w.server.base_url)
        try:
            assert browser.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
            assert (
                browser.submit(
                    "playlists",
                    {
                        "history_user": "invented-history",
                        "history_source": "manual",
                        **LASTFM_SOURCES,
                        "history_key": HISTORY_KEY,
                    },
                    "playlists/connection",
                ).status_code
                == 303
            )
            if vanished:
                shutil.rmtree(nd.music / owned.relative_folder)
                nd.scan(full=True)
                assert not w.server.call(lambda: w.services.engine.owned_album(album_id)).songs
            _, ident = frozen_run(w, release=base if vanished else alternate, song_index=2)

            async def freeze_matched() -> None:
                run = await service.repo.run(ident)
                original = Track.model_validate(run["data"]["selected"][0])
                matched = await service.matched_edition(original)
                assert matched and matched.release == str(base.ref)
                assert matched.isrc == original.isrc
                assert not await service.repo.store.fetchall("SELECT * FROM placeholders")
                run["data"]["selected"] = [matched.model_dump()]
                run["data"]["releases"] = [
                    {
                        "ref": str(base.ref),
                        "fingerprint": release_fingerprint(base),
                        "title": base.title,
                        "artist": base.artist,
                        "tracks": len(base.tracks),
                    }
                ]
                await service.repo.update(ident, "preview", run["data"])

            w.server.call(freeze_matched)
            published = publish_frozen(w, ident)
            assert published["state"] == "published", published["error"]
            assert len(published["data"]["native_ids"]) == 1
            assert not w.server.call(
                lambda: service.repo.store.fetchall("SELECT * FROM pending_placeholders")
            )
            if not vanished:
                assert all(
                    hashlib.sha256(p.read_bytes()).hexdigest() == sha for p, sha in files.items()
                )
                after = nd.client().ok("getAlbum", {"id": album_id})["album"]["song"]
                by_id = {s["id"]: s for s in after}
                for s in before:
                    for key in ("id", "title", "artist", "track", "discNumber", "albumId"):
                        assert by_id[s["id"]].get(key) == s.get(key)
        finally:
            browser.close()

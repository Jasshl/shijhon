"""Edition copies and restores with disposable Navidrome accounts and exact native IDs."""

from __future__ import annotations

import json
from typing import Any

import pytest

from shijhon.playlists.editions import history, keep, restore
from shijhon.playlists.model import Connection, Definition, PlaylistError, SignInRefused, Track
from shijhon.playlists.resolve import native_track
from shijhon.playlists.service import Playlists
from tests.acceptance.test_R_playlist_requests import world as world
from tests.acceptance.test_R_playlists import connected_admin, wait_state
from tests.harness.dashboard import Browser
from tests.harness.delivery import DeliveryWorld


async def publish(service: Playlists, connection: Connection, mix: str, tracks: list[Track]) -> str:
    """Freeze real library IDs, as after selection, then let the ordinary publisher write."""
    async with service.changes:
        rules = Definition(name="Still evenings", count=len(tracks), max_per_artist=len(tracks))
        await service.repo.store.execute(
            "UPDATE playlist_mixes SET definition=? WHERE id=?", [rules.model_dump_json(), mix]
        )
        saved = await service.repo.mix(mix, connection.user_id)
        run = await service.repo.enqueue(mix)
        data = {
            "definition": rules.model_dump(),
            "selected": [t.model_dump() for t in tracks],
            "curation": {"kept_repeats": True},
            "native_ids": [t.id for t in tracks],
            "original_name": rules.name,
            "baseline": saved["published"],
            "enable_after": True,
        }
        await service.repo.update(run, "publishing", data)
        await service.publish(connection, saved, run, data)
    return run


async def first_mix(service: Playlists) -> tuple[Connection, str, str, list[Track]]:
    connection = await connected_admin(service)
    answer = await service.client.call(connection, "search3", [("query", "Still Water")])
    found = {row["title"]: native_track(row) for row in answer["searchResult3"]["song"]}
    live, studio = found["Still Water (Live)"], found["Still Water"]
    tracks = [live, studio, live]
    mix = await service.repo.create(connection.user_id, Definition())
    run = await publish(service, connection, mix, tracks)
    return connection, mix, run, tracks


def test_keep_then_restore_preserves_order_repeats_and_schedule(
    world: tuple[DeliveryWorld, Browser],
) -> None:
    w, browser = world
    service = w.services.playlists
    assert service
    connection, mix, first, tracks = w.server.call(lambda: first_mix(service))
    page = f"playlists/{mix}"
    url = f"{page}/editions"
    html = browser.get(page).text
    assert "Keep this week\u2019s mix" in html and "Previous editions" in html
    form = {"csrf": browser.csrf(), "run": first, "action": "keep"}
    assert browser.post(url, form).status_code == 303
    saved = w.server.call(
        lambda: service.repo.store.fetchone("SELECT * FROM playlist_kept WHERE run=?", [first])
    )
    assert saved and saved["verified"]
    copy = saved["playlist_id"]
    second = w.server.call(lambda: publish(service, connection, mix, [tracks[1]]))
    before = w.server.call(lambda: service.repo.mix(mix, connection.user_id))
    original = before["playlist_id"]
    assert original != copy

    def ids(ident: str) -> list[str]:
        current = w.server.call(lambda: service.client.playlist(connection, ident))
        return [s["id"] for s in current["entry"]]

    assert ids(original) == [tracks[1].id]
    assert ids(copy) == [s.id for s in tracks]
    versions = browser.get(f"{url}?show={first}")
    assert versions.status_code == 200 and "Restore this edition" in versions.text
    assert "Still Water (Live)" in versions.text and "Inkwell &amp; Reed" in versions.text
    assert saved["name"] in versions.text
    restore_form = form | {"action": "restore", "current": second}
    assert browser.post(url, restore_form).status_code == 303
    restored = w.server.call(lambda: service.repo.runs(mix))[0]
    assert restored["id"] not in (first, second)
    result = wait_state(w, restored["id"], ("published", "uncertain", "failed"))
    assert result["state"] == "published", result["error"]
    assert ids(original) == [s.id for s in tracks]
    after = w.server.call(lambda: service.repo.mix(mix, connection.user_id))
    assert after["playlist_id"] == original and after["enabled"]
    assert after["due"] == before["due"] and after["definition"] == before["definition"]
    # Reposting after a lost dashboard response makes neither a new copy nor a new run.
    assert browser.post(url, form).status_code == 303
    assert browser.post(url, restore_form).status_code == 303
    assert len(w.server.call(lambda: service.repo.runs(mix))) == 3
    w.server.call(
        lambda: service.repo.store.execute("DELETE FROM playlist_mixes WHERE id=?", [mix])
    )
    assert ids(copy) == [s.id for s in tracks]


def test_kept_copy_recovers_lost_native_responses_once_and_does_not_follow_edits(
    world: tuple[DeliveryWorld, Browser], monkeypatch: pytest.MonkeyPatch
) -> None:
    w, _ = world
    service = w.services.playlists
    assert service
    connection, mix, first, tracks = w.server.call(lambda: first_mix(service))
    call = service.client.call
    mutations = []

    async def lost(conn: Any, method: str, params: Any = ()) -> dict[str, Any]:
        result = await call(conn, method, params)
        if method in ("createPlaylist", "updatePlaylist"):
            mutations.append(method)
            raise PlaylistError("Lost native response")
        return result

    monkeypatch.setattr(service.client, "call", lost)
    for _ in range(2):
        with pytest.raises(PlaylistError, match="Lost native response"):
            w.server.call(lambda: keep(service, connection, mix, first))
    name = w.server.call(lambda: keep(service, connection, mix, first))
    assert name.startswith("Still evenings")
    assert w.server.call(lambda: keep(service, connection, mix, first)) == name
    assert mutations == ["createPlaylist", "updatePlaylist"]
    saved = w.server.call(
        lambda: service.repo.store.fetchone("SELECT * FROM playlist_kept WHERE run=?", [first])
    )
    assert saved["verified"]
    native = w.server.call(lambda: service.client.playlist(connection, saved["playlist_id"]))
    assert [s["id"] for s in native["entry"]] == [s.id for s in tracks]


@pytest.mark.parametrize("partial", [{}, {"playlist": {}}])
def test_kept_copy_retries_a_refused_create_but_only_rechecks_an_incomplete_success(
    world: tuple[DeliveryWorld, Browser], monkeypatch: pytest.MonkeyPatch, partial: dict[str, Any]
) -> None:
    w, _ = world
    service = w.services.playlists
    assert service
    connection, mix, first, _ = w.server.call(lambda: first_mix(service))
    call = service.client.call
    attempts = 0
    refuse_read = True

    async def interrupted(conn: Any, method: str, params: Any = ()) -> dict[str, Any]:
        nonlocal attempts, refuse_read
        if method == "createPlaylist":
            attempts += 1
            if attempts == 1:
                raise SignInRefused()
            await call(conn, method, params)
            return partial
        if method == "getPlaylist" and refuse_read:
            refuse_read = False
            raise SignInRefused()
        return await call(conn, method, params)

    def row() -> Any:
        return w.server.call(
            lambda: service.repo.store.fetchone("SELECT * FROM playlist_kept WHERE run=?", [first])
        )

    monkeypatch.setattr(service.client, "call", interrupted)
    with pytest.raises(SignInRefused):
        w.server.call(lambda: keep(service, connection, mix, first))
    assert row() is None
    with pytest.raises(PlaylistError, match="Check the copy again"):
        w.server.call(lambda: keep(service, connection, mix, first))
    assert not row()["playlist_id"]
    # A refused check after the actual create cannot authorize a second native write.
    with pytest.raises(SignInRefused):
        w.server.call(lambda: keep(service, connection, mix, first))
    bound = row()["playlist_id"]
    assert bound
    w.server.call(lambda: keep(service, connection, mix, first))
    assert attempts == 2 and row()["verified"] and row()["playlist_id"] == bound


def test_restore_refuses_other_accounts_stale_forms_changed_music_and_unpublished_runs(
    world: tuple[DeliveryWorld, Browser],
) -> None:
    w, browser = world
    service = w.services.playlists
    assert service
    conn, mix, first, tracks = w.server.call(lambda: first_mix(service))
    second = w.server.call(lambda: publish(service, conn, mix, [tracks[1]]))
    current = w.server.call(lambda: service.repo.mix(mix, conn.user_id))
    with pytest.raises(PlaylistError, match="changed"):
        w.server.call(lambda: restore(service, conn, mix, first, first))
    w.nd.create_user("elsewhere", "invented-password")
    outsider = Browser(w.server.base_url)
    try:
        assert outsider.sign_in("elsewhere", "invented-password").status_code == 303
        for action in ("keep", "restore"):
            response = outsider.post(
                f"playlists/{mix}/editions",
                {"csrf": outsider.csrf(), "action": action, "run": first, "current": second},
            )
            assert "Still evenings" not in response.text
        assert "Still evenings" not in outsider.get(f"playlists/{mix}/editions?show={first}").text
    finally:
        outsider.close()
    assert not w.server.call(
        lambda: service.repo.store.fetchone("SELECT 1 FROM playlist_kept WHERE run=?", [first])
    )
    w.server.call(
        lambda: service.client.call(
            conn,
            "updatePlaylist",
            [("playlistId", current["playlist_id"]), ("comment", "Keep this edit")],
        )
    )
    path = f"playlists/{mix}/editions"
    response = browser.post(
        path, {"csrf": browser.csrf(), "action": "restore", "run": first, "current": second}
    )
    assert response.status_code == 303
    assert "changed in a music app" in browser.get(path).text
    native = w.server.call(lambda: service.client.playlist(conn, current["playlist_id"]))
    assert native["comment"] == "Keep this edit" and [s["id"] for s in native["entry"]] == [
        tracks[1].id
    ]

    # Old publications remain accessible even after more than the detail page's 20 runs.
    async def intervening() -> None:
        for index in range(22):
            await service.repo.store.execute(
                "INSERT INTO playlist_runs(id,mix,created,state,data) VALUES(?,?,?,'discarded',?)",
                [f"{mix}-{index}", mix, 1e11 + index, json.dumps({"native_ids": [tracks[0].id]})],
            )

    w.server.call(intervening)
    assert [e["id"] for e in w.server.call(lambda: history(service, current))] == [second, first]
    with pytest.raises(PlaylistError, match="unavailable"):
        w.server.call(lambda: keep(service, conn, mix, f"{mix}-0"))


def test_restore_with_a_lost_reply_reconciles_one_exact_native_write(
    world: tuple[DeliveryWorld, Browser], monkeypatch: pytest.MonkeyPatch
) -> None:
    w, _ = world
    service = w.services.playlists
    assert service
    connection, mix, first, tracks = w.server.call(lambda: first_mix(service))
    second = w.server.call(lambda: publish(service, connection, mix, [tracks[1]]))
    call = service.client.call
    mutations = []

    async def lost(conn: Any, method: str, params: Any = ()) -> dict[str, Any]:
        result = await call(conn, method, params)
        if method in ("createPlaylist", "updatePlaylist"):
            mutations.append(method)
            raise PlaylistError("Lost native response")
        return result

    monkeypatch.setattr(service.client, "call", lost)
    run = w.server.call(lambda: restore(service, connection, mix, first, second))
    held = wait_state(w, run, ("uncertain", "published", "failed"))
    assert held["state"] == "uncertain", held
    assert w.server.call(lambda: restore(service, connection, mix, first, second)) == run
    w.server.call(lambda: service.requests.rerun(connection.user_id, mix, actor=""))
    done = wait_state(w, run, ("uncertain", "published", "failed"))
    assert done["state"] == "published", done
    assert done["data"]["native_ids"] == [s.id for s in tracks]
    assert mutations == ["createPlaylist"]


def test_a_song_that_disappeared_never_creates_a_shorter_copy_or_restore(
    world: tuple[DeliveryWorld, Browser],
) -> None:
    w, _ = world
    service = w.services.playlists
    assert service
    connection, mix, first, tracks = w.server.call(lambda: first_mix(service))
    second = w.server.call(lambda: publish(service, connection, mix, [tracks[1]]))
    # A formerly published recording is no longer available to this account.
    w.server.call(
        lambda: service.repo.store.execute(
            "UPDATE playlist_runs SET data=json_set(data,'$.native_ids[1]','missing-song')"
            " WHERE id=?",
            [first],
        )
    )
    with pytest.raises(PlaylistError):
        w.server.call(lambda: keep(service, connection, mix, first))
    assert not w.server.call(
        lambda: service.repo.store.fetchone("SELECT * FROM playlist_kept WHERE run=?", [first])
    )
    run = w.server.call(lambda: restore(service, connection, mix, first, second))
    result = wait_state(w, run, ("failed", "uncertain", "published"))
    assert result["state"] == "failed", result
    original = w.server.call(lambda: service.repo.mix(mix, connection.user_id))
    native = w.server.call(lambda: service.client.playlist(connection, original["playlist_id"]))
    assert [s["id"] for s in native["entry"]] == [tracks[1].id]

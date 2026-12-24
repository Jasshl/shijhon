"""Native authorization and playlist snapshots on disposable stock Navidrome."""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from pydantic import SecretStr

from shijhon.downloads import Preparation
from shijhon.downloads.model import Authorization, PreparationError, SignInRequired
from shijhon.playlists.model import (
    NO_SAVED_SIGN_IN,
    REFUSED_FOR_NOW,
    SIGN_IN_AGAIN,
    SignInRefused,
)
from tests.conftest import NavidromeFactory
from tests.harness.agents import consent_page
from tests.harness.dashboard import Browser, sign_in_once
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.fake_addon import FakeTrack
from tests.harness.library import Album, Track, write_album
from tests.harness.navidrome import ADMIN_PASSWORD, ADMIN_USER


@pytest.fixture(scope="module")
def world(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[DeliveryWorld]:
    nd = navidrome_factory()
    write_album(nd.music, Album("Invented owner", "Native audio", (Track("Owned song", 1),)))
    nd.scan()
    with delivery_world(nd, tmp_path_factory.mktemp("audio-preparation")) as world:
        world.app.dashboard.attempts.limit = 10_000  # (each test signs in)
        yield world


@pytest.fixture
def preparation(world: DeliveryWorld) -> Iterator[tuple[Preparation, str]]:
    sign_in_once(world.server.base_url, ADMIN_USER, ADMIN_PASSWORD)

    async def setup() -> tuple[Preparation, str]:
        service = world.services.downloads
        assert service is not None
        login = await service.client.login(ADMIN_USER, ADMIN_PASSWORD, "127.0.0.1")
        await service.connect(login["id"], ADMIN_USER)
        return service, login["id"]

    service, owner = world.server.call(setup)
    yield service, owner


async def create_playlist(service: Preparation, owner: str, songs: list[str]) -> str:
    auth = await service.connection(owner, ADMIN_USER)
    reply = await service.client.call(
        auth,
        "createPlaylist",
        [("name", "Handmade native playlist"), *[("songId", s) for s in songs]],
    )
    return str(reply["playlist"]["id"])


async def drain(service: Preparation) -> None:
    while work := await service._claim():
        await service._work(*work)


async def wait_batch(service: Preparation, ident: str, owner: str, states: tuple[str, ...]) -> None:
    with anyio.fail_after(30):
        while True:
            batch = await service.repo.batch(ident, owner)
            if batch["state"] in states:
                return
            wake = service.wake
            with anyio.move_on_after(0.05):
                await wake.wait()


def test_native_only_connection_and_owned_duplicates_need_no_audio_fetch(
    world: DeliveryWorld, preparation: tuple[Preparation, str]
) -> None:
    service, owner = preparation
    owned = world.nd.native("GET", "song").json()[0]
    path = world.nd.music / owned["path"]
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    fetches = world.services.download_first.fetches

    async def run() -> None:
        # The saved sign-in carries no history username or key and no AI connection.
        assert service.playlists is not None
        signed_in = await service.playlists.repo.connection(owner)
        assert signed_in is not None
        assert not signed_in.history_user and not signed_in.history_key.get_secret_value()
        assert signed_in.backend == "none" and not signed_in.api_key.get_secret_value()
        playlist = await create_playlist(service, owner, [owned["id"], owned["id"]])
        ident = await service.prepare(owner, ADMIN_USER, playlist)
        await wait_batch(service, ident, owner, ("complete", "finished"))
        batch = (await service.repo.batches(owner))[0]
        assert batch["id"] == ident and batch["state"] == "complete", batch
        assert (batch["total"], batch["unique"], batch["available"]) == (2, 1, 2)
        auth = await service.connection(owner, ADMIN_USER)
        current = await service.client.playlist(auth, playlist)
        assert [s["id"] for s in current["entry"]] == [owned["id"], owned["id"]]

    world.server.call(run)
    assert world.services.download_first.fetches == fetches
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


def test_failed_downloads_show_their_original_positions_and_keep_the_return_page(
    world: DeliveryWorld, preparation: tuple[Preparation, str]
) -> None:
    service, owner = preparation
    store = service.repo.store

    async def insert() -> None:
        async with store.transaction() as db:
            await db.execute(
                "INSERT INTO audio_batches(id,owner,generation,library_id,playlist_id,title,"
                "snapshot,created,state) VALUES ('batchtest',?,'g',1,'p','Sky','[]',1,'finished')",
                [owner],
            )
            await db.executemany(
                "INSERT INTO audio_items(batch,song_id,position,entries,title,artist,state,error)"
                " VALUES ('batchtest',?,?,1,?,'Cloud','failed','No source')",
                [(str(n), n, f"Song {n}") for n in range(8000, 8051)],
            )

    world.server.call(insert)
    browser = Browser(world.server.base_url)
    try:
        browser.sign_in(ADMIN_USER, ADMIN_PASSWORD)
        assert "batchtest/failed" in browser.get("downloads").text
        route = "downloads/batchtest/failed?start=20"
        first = browser.get(route).text
        assert "Failed songs in Sky" in first and "Song 8050" not in first
        assert "start=20&amp;offset=50" in first and "No source" in first
        last = browser.get(route + "&offset=50").text
        assert "#8051 <strong>Song 8050" in last and "Retry all failed songs" in last
        assert "downloads?offset=20#batch-batchtest" in last
    finally:
        browser.close()
        world.server.call(lambda: store.execute("DELETE FROM audio_batches WHERE id='batchtest'"))


def test_real_native_foreign_playlist_and_recreated_owner_are_refused(
    world: DeliveryWorld, preparation: tuple[Preparation, str]
) -> None:
    service, owner = preparation
    helper = world.nd.native(
        "POST",
        "user",
        json={
            "userName": "audio-helper",
            "name": "Audio helper",
            "password": "invented-audio-helper",
            "isAdmin": True,
        },
    ).json()["id"]
    other = world.nd.client("audio-helper", "invented-audio-helper")
    try:
        playlist = other.request("createPlaylist", {"name": "Foreign playlist"}).json()[
            "subsonic-response"
        ]["playlist"]["id"]
    finally:
        other.close()

    async def run() -> None:
        with pytest.raises(PreparationError, match="owned by your account"):
            await service.prepare(owner, ADMIN_USER, playlist)

    async def refused() -> None:
        # Another account's saved sign-in, or none, never connects this account.
        with pytest.raises(SignInRequired) as missing:
            await service.connect(helper, ADMIN_USER)
        assert str(missing.value) == NO_SAVED_SIGN_IN

    async def connected() -> None:
        await service.connect(helper, "audio-helper")

    world.server.call(run)
    world.server.call(refused)
    sign_in_once(world.server.base_url, "audio-helper", "invented-audio-helper")
    world.server.call(refused)
    world.server.call(connected)
    world.nd.native("DELETE", f"user/{helper}")
    world.nd.native(
        "POST",
        "user",
        json={
            "userName": "audio-helper",
            "name": "Replacement",
            "password": "invented-audio-helper",
            "isAdmin": True,
        },
    )

    async def recreated() -> None:
        with pytest.raises(SignInRequired) as stale:
            await service.connection(helper, "audio-helper")
        assert str(stale.value) == SIGN_IN_AGAIN

    world.server.call(recreated)


def test_dashboard_snapshot_and_app_download_join_one_real_acquisition(
    world: DeliveryWorld, preparation: tuple[Preparation, str]
) -> None:
    service, owner = preparation
    addon = world.addon("Local audio preparation")
    song, tracks, _audio = world.placeholder_track("prepare-join", [addon], body_delay=0.8)
    world.add_source(addon)

    async def run() -> str:
        playlist = await create_playlist(service, owner, [song, song])
        ident = await service.prepare(owner, ADMIN_USER, playlist)
        return ident

    ident = world.server.call(run)
    fetches = world.services.download_first.fetches
    client = world.client()
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            response = pool.submit(client.request, "download", {"id": song})
            world.server.call(lambda: wait_batch(service, ident, owner, ("complete", "finished")))
            downloaded = response.result(timeout=45)
            assert downloaded.status_code == 200 and downloaded.headers["content-type"].startswith(
                "audio/"
            )
    finally:
        client.close()
    batch = world.server.call(lambda: service.repo.batch(ident, owner))
    assert batch["state"] == "complete"
    assert world.services.download_first.fetches - fetches == 1
    assert addon.stream_calls[tracks[addon].key()] == 1


def test_real_native_password_reset_stales_saved_authorization(
    world: DeliveryWorld, preparation: tuple[Preparation, str]
) -> None:
    service, _owner = preparation
    user = world.nd.native(
        "POST",
        "user",
        json={
            "userName": "audio-stale",
            "name": "Audio stale",
            "password": "invented-audio-old",
            "isAdmin": True,
        },
    ).json()["id"]

    sign_in_once(world.server.base_url, "audio-stale", "invented-audio-old")

    async def setup() -> None:
        await service.connect(user, "audio-stale")

    world.server.call(setup)
    current = world.nd.native("GET", f"user/{user}").json()
    world.nd.native("PUT", f"user/{user}", json={**current, "password": "invented-audio-new"})

    async def check() -> None:
        for adopt in (False, True):  # no newer sign-in to take up yet
            with pytest.raises(SignInRequired) as stale:
                await service.connection(user, "audio-stale", adopt=adopt)
            # Refused once (and not offered again within the minute): it could be
            # Navidrome's login limit, so the page says to try again shortly.
            assert str(stale.value) == REFUSED_FOR_NOW

    world.server.call(check)
    # A sign-in with the new password is all it takes; the worker's own checks never
    # take it up, and the Downloads page shows the playlists with it, saving nothing:
    # Prepare saves it.
    sign_in_once(world.server.base_url, "audio-stale", "invented-audio-new")
    song = world.nd.native("GET", "song").json()[0]["id"]

    async def renewed() -> None:
        assert service.playlists is not None
        with pytest.raises(SignInRequired):
            await service.connection(user, "audio-stale")
        auth = await service.connection(user, "audio-stale", adopt=True)
        saved = await service.playlists.repo.connection(user)
        assert saved is not None and auth.token == saved.token
        row = await service.repo.owner(user)
        assert row is not None and saved.token.get_secret_value() not in row["authorization"]
        reply = await service.client.call(
            auth, "createPlaylist", [("name", "After the change"), ("songId", song)]
        )
        await service.prepare(user, "audio-stale", reply["playlist"]["id"])
        assert await service.connection(user, "audio-stale") == auth

    world.server.call(renewed)


def test_cancel_waiting_native_batch_never_requests_audio(
    world: DeliveryWorld, preparation: tuple[Preparation, str]
) -> None:
    service, owner = preparation
    world.clear_sources()
    addon = world.addon("Local queued audio")
    song, tracks, _audio = world.placeholder_track("prepare-cancel", [addon])
    world.add_source(addon)

    async def run() -> None:
        bulk = world.services.download_first.bulk
        assert bulk
        before = bulk.downloads
        bulk.downloads = 1
        source = (await world.services.sources.enabled())[0]
        release = bulk.observe_playback(source)
        try:
            playlist = await create_playlist(service, owner, [song])
            ident = await service.prepare(owner, ADMIN_USER, playlist)
            with anyio.fail_after(10):
                while True:
                    items = await service.repo.store.fetchall(
                        "SELECT state FROM audio_items WHERE batch=?", [ident]
                    )
                    if items[0]["state"] == "waiting":
                        break
                    wake = service.wake
                    with anyio.move_on_after(0.02):
                        await wake.wait()
            await service.action(owner, ADMIN_USER, ident, "cancel")
            release()
            await wait_batch(service, ident, owner, ("canceled",))
            batch = (await service.repo.batches(owner))[0]
            assert batch["failed"] == 0 and batch["available"] == 0
            assert not addon.stream_calls.get(tracks[addon].key())
        finally:
            release()
            bulk.downloads = before
            bulk.changed()

    world.server.call(run)


def test_a_rate_limited_add_on_pauses_its_batch_instead_of_failing_it(
    world: DeliveryWorld, preparation: tuple[Preparation, str]
) -> None:
    service, owner = preparation
    world.clear_sources()
    addon = world.addon("Local paced audio")  # its 429s name "Retry-After: 1"
    placed = [
        world.placeholder_track(f"prepare-paced-{i}", [addon], rate_limit_streams=int(i == 0))
        for i in range(3)
    ]
    world.add_source(addon)

    async def run() -> None:
        playlist = await create_playlist(service, owner, [song for song, _, _ in placed])
        ident = await service.prepare(owner, ADMIN_USER, playlist)
        await wait_batch(service, ident, owner, ("complete", "finished", "paused"))
        shown = (await service.repo.batches(owner))[0]
        assert shown["id"] == ident and shown["state"] == "complete", shown
        assert (shown["available"], shown["failed"]) == (3, 0)

    world.server.call(run)
    first = placed[0][1][addon].key()
    assert addon.stream_calls[first] == 2  # asked again once its time had passed
    assert all(addon.stream_calls[tracks[addon].key()] == 1 for _, tracks, _ in placed[1:])


def test_real_stop_pauses_snapshot_until_explicit_resume(
    navidrome_factory: NavidromeFactory, tmp_path: Path
) -> None:
    nd = navidrome_factory()
    with delivery_world(nd, tmp_path) as first:
        sign_in_once(first.server.base_url, ADMIN_USER, ADMIN_PASSWORD)
        addon = first.addon("Local before restart")
        one, _tracks, _one_audio = first.placeholder_track("restart-one", [addon])
        two, tracks, two_audio = first.placeholder_track("restart-two", [addon])
        first.add_source(addon)
        client = first.client()
        try:
            assert client.request("download", {"id": one}).status_code == 200
        finally:
            client.close()

        async def enqueue() -> tuple[str, str]:
            service = first.services.downloads
            assert service
            login = await service.client.login(ADMIN_USER, ADMIN_PASSWORD, "127.0.0.1")
            owner = login["id"]
            await service.connect(owner, ADMIN_USER)
            playlist = await create_playlist(service, owner, [one, two])
            bulk = first.services.download_first.bulk
            assert bulk
            bulk.downloads = 1
            bulk.observe_playback((await first.services.sources.enabled())[0])
            ident = await service.prepare(owner, ADMIN_USER, playlist)
            with anyio.fail_after(10):
                while True:
                    rows = await service.repo.store.fetchall(
                        "SELECT song_id,state FROM audio_items WHERE batch=?", [ident]
                    )
                    states = {row["song_id"]: row["state"] for row in rows}
                    if states.get(one) == "available" and states.get(two) == "waiting":
                        return owner, ident
                    wake = service.wake
                    with anyio.move_on_after(0.02):
                        await wake.wait()

        owner, ident = first.server.call(enqueue)
        isrc = tracks[addon].isrc
    with delivery_world(nd, tmp_path) as second:
        service = second.services.downloads
        assert service
        second.clear_sources()
        replacement = second.addon("Local after restart")
        replacement.add(FakeTrack(isrc=isrc, audio=two_audio))
        second.add_source(replacement)

        async def resume() -> None:
            batch = await service.repo.batch(ident, owner)
            assert batch["state"] == "paused"
            assert not replacement.stream_calls
            shown = (await service.repo.batches(owner))[0]
            assert shown["available"] == 1
            await service.action(owner, ADMIN_USER, ident, "resume")
            await wait_batch(service, ident, owner, ("complete", "finished"))
            assert (await service.repo.batch(ident, owner))["state"] == "complete"

        second.server.call(resume)
        assert replacement.stream_calls[isrc] == 1


@pytest.mark.parametrize("queued", [False, True])
def test_downloads_recover_from_a_password_change_near_navidrome_login_limit(
    navidrome_factory: NavidromeFactory, tmp_path: Path, queued: bool
) -> None:
    """Navidrome 0.65.0 refuses every login of a user from one address after 5 failed ones
    in its window, the right password included, with the answer it gives a wrong one. After
    a password change, the Downloads page and Prepare check the new sign-in without
    offering the stale copy first, so a window one failure short of the limit doesn't lock
    the person out: with nothing under way, and (``queued``) while a batch the worker has
    not got to yet waits with the stale copy, which the new sign-in's higher token epoch
    shows to be from before the change. When the limit holds, the page says to try again
    shortly instead of only asking for a new sign-in."""
    nd = navidrome_factory({"ND_AUTHREQUESTLIMIT": None, "ND_AUTHWINDOWLENGTH": "300s"})
    write_album(nd.music, Album("Invented limit", "Limited audio", (Track("Limited song", 1),)))
    nd.scan()
    old_password, new_password = "invented-limit-old", "invented-limit-new"
    user = nd.create_user("limited", old_password)
    with delivery_world(nd, tmp_path) as w:
        service = w.services.downloads
        assert service is not None and service.playlists is not None
        playlists = service.playlists
        browser = Browser(w.server.base_url)

        def copy() -> str:
            async def read() -> str:
                row = await service.repo.owner(user)
                return (
                    json.loads(row["authorization"])["token"]
                    if row and row["authorization"]
                    else ""
                )

            return w.server.call(read)

        def settled() -> None:
            async def wait() -> None:
                with anyio.fail_after(30):
                    while await service.repo.store.fetchone(
                        "SELECT 1 FROM audio_batches WHERE owner=?"
                        " AND state IN ('queued','running','canceling')",
                        [user],
                    ):
                        wake = service.wake
                        with anyio.move_on_after(0.05):
                            await wake.wait()

            w.server.call(wait)

        def spend(count: int) -> None:
            """Failed logins of the account, counted where Shijhon's own checks are."""

            async def fail() -> None:
                for _ in range(count):
                    wrong = Authorization(
                        user_id=user,
                        username="limited",
                        token=SecretStr(secrets.token_hex(16)),
                        salt=SecretStr("invented-salt"),
                    )
                    with pytest.raises(SignInRefused):
                        await service.client.call(wrong, "ping")

            w.server.call(fail)

        try:
            assert browser.sign_in("limited", old_password).status_code == 303
            song = nd.native("GET", "song").json()[0]["id"]
            own = nd.client("limited", old_password)
            try:
                playlist, waiting = (
                    own.request("createPlaylist", {"name": name, "songId": song}).json()[
                        "subsonic-response"
                    ]["playlist"]["id"]
                    for name in ("Near the limit", "Waiting")
                )
            finally:
                own.close()

            def prepare(which: str = playlist) -> int:
                return browser.post(
                    "downloads/prepare", {"csrf": browser.csrf(), "playlist": which}
                ).status_code

            async def idle() -> None:
                return None  # (the worker has not got to the queued batch yet)

            if queued:
                service._claim = idle  # type: ignore[method-assign]
                assert prepare(waiting) == 303
            else:
                assert prepare() == 303
                settled()
            stale = copy()
            assert stale
            account = nd.native("GET", f"user/{user}").json()
            nd.native("PUT", f"user/{user}", json={**account, "password": new_password})
            spend(4)  # one failed login short of Navidrome's limit
            assert browser.sign_in("limited", new_password, again=True).status_code == 303
            shown = browser.get("downloads").text
            assert "Connected as limited" in shown, shown
            assert REFUSED_FOR_NOW not in shown and SIGN_IN_AGAIN not in shown
            assert prepare() == 303
            saved = w.server.call(lambda: playlists.repo.connection(user))
            assert saved is not None and saved.epoch == 1
            assert copy() == saved.token.get_secret_value() != stale
            if queued:
                # The waiting batch paused for Resume with the new copy; the worker goes on.
                waited = w.server.call(lambda: service.repo.batches(user))
                assert {b["playlist_id"]: b["state"] for b in waited}[waiting] == "paused"
                del service._claim
            settled()

            # One more failed login: Navidrome refuses the working copy too, for now.
            spend(1)
            shown = browser.get("downloads").text
            assert REFUSED_FOR_NOW in shown and SIGN_IN_AGAIN not in shown
            assert copy() == saved.token.get_secret_value()
        finally:
            browser.close()


def spend_failures(w: DeliveryWorld, user: str, name: str, count: int) -> None:
    """Failed logins of the account, counted where Shijhon's own checks are (Navidrome's
    limit counts them per address and username, whatever the token)."""
    service = w.services.downloads
    assert service is not None

    async def fail() -> None:
        assert service is not None
        for _ in range(count):
            wrong = Authorization(
                user_id=user,
                username=name,
                token=SecretStr(secrets.token_hex(16)),
                salt=SecretStr("invented-salt"),
            )
            with pytest.raises(SignInRefused):
                await service.client.call(wrong, "ping")

    w.server.call(fail)


def test_a_burst_right_after_a_password_change_leaves_the_new_sign_in_working(
    navidrome_factory: NavidromeFactory, tmp_path: Path
) -> None:
    """Navidrome accepted the saved token a moment ago (a page load), and Navidrome's login
    limit allows two more failed logins of the account. The password is reset, and a burst
    of Playlists, Downloads and worker checks with the old token follows at once. They ask
    Navidrome one at a time, so the first refusal stops the rest and the burst costs one
    failed login: the sign-in with the new password then works on the Downloads page and
    for Prepare audio, instead of Navidrome refusing it too for a while."""
    nd = navidrome_factory({"ND_AUTHREQUESTLIMIT": None, "ND_AUTHWINDOWLENGTH": "300s"})
    write_album(nd.music, Album("Invented burst", "Burst audio", (Track("Burst song", 1),)))
    nd.scan()
    old_password, new_password = "invented-burst-old", "invented-burst-new"
    user = nd.create_user("burst", old_password)
    with delivery_world(nd, tmp_path) as w:
        service, playlists = w.services.downloads, w.services.playlists
        assert service is not None and playlists is not None
        browser = Browser(w.server.base_url)
        try:
            assert browser.sign_in("burst", old_password).status_code == 303
            song = nd.native("GET", "song").json()[0]["id"]
            own = nd.client("burst", old_password)
            try:
                playlist = own.request("createPlaylist", {"name": "Burst", "songId": song}).json()[
                    "subsonic-response"
                ]["playlist"]["id"]
            finally:
                own.close()
            saved = w.server.call(lambda: playlists.repo.connection(user))
            assert saved is not None
            assert "Connected as burst" in browser.get("downloads").text  # (accepted now)
            spend_failures(w, user, "burst", 3)
            account = nd.native("GET", f"user/{user}").json()
            nd.native("PUT", f"user/{user}", json={**account, "password": new_password})

            async def burst() -> list[str]:
                assert service is not None and playlists is not None and saved is not None
                answers: list[str] = []

                async def check(client: Any) -> None:
                    assert saved is not None
                    try:
                        await client.call(saved, "getUser", [("username", "burst")])
                        answers.append("accepted")
                    except SignInRefused:
                        answers.append("refused")

                async with anyio.create_task_group() as group:
                    for client in (playlists.client, service.client) * 4:
                        group.start_soon(check, client)
                return answers

            assert w.server.call(burst) == ["refused"] * 8
            assert browser.sign_in("burst", new_password, again=True).status_code == 303
            shown = browser.get("downloads").text
            assert "Connected as burst" in shown, shown
            assert REFUSED_FOR_NOW not in shown
            prepared = browser.post(
                "downloads/prepare", {"csrf": browser.csrf(), "playlist": playlist}
            )
            assert prepared.status_code == 303, prepared.text
        finally:
            browser.close()


def test_an_agent_sign_in_saves_and_ends_sessions_while_navidromes_limit_holds(
    navidrome_factory: NavidromeFactory, tmp_path: Path
) -> None:
    """After an administrator's reset, the person enters the new password while connecting
    an agent, while Navidrome's limit on failed logins holds for the account's checks from
    Shijhon. Navidrome's own sign-in accepts the password and the account's identity and
    library access check out, so the sign-in is saved with its higher token epoch and ends
    the account's older dashboard sessions, as a dashboard sign-in does. No Subsonic check
    of the new token stands in the way; choosing the agent's permissions, which uses the
    saved sign-in, waits until the limit's window ends."""
    nd = navidrome_factory({"ND_AUTHREQUESTLIMIT": None, "ND_AUTHWINDOWLENGTH": "300s"})
    old_password, new_password = "invented-agent-old", "invented-agent-new"
    user = nd.create_user("agent-limit", old_password)
    with delivery_world(nd, tmp_path, agents=True) as w:
        playlists = w.services.playlists
        assert playlists is not None
        older = Browser(w.server.base_url)
        try:
            assert older.sign_in("agent-limit", old_password).status_code == 303
            before = w.server.call(lambda: playlists.repo.connection(user))
            assert before is not None and before.epoch == 0
            account = nd.native("GET", f"user/{user}").json()
            nd.native("PUT", f"user/{user}", json={**account, "password": new_password})
            spend_failures(w, user, "agent-limit", 5)  # Navidrome's limit holds now
            with httpx.Client(timeout=60) as http:
                consent_page(
                    http, w.server.base_url, "agent-limit", new_password, "status", "Limit"
                )
            saved = w.server.call(lambda: playlists.repo.connection(user))
            assert saved is not None and saved.epoch == 1
            assert saved.token.get_secret_value() != before.token.get_secret_value()
            ended = older.get("downloads")
            assert ended.status_code == 303 and "/sign-in" in ended.headers["location"]
        finally:
            older.close()

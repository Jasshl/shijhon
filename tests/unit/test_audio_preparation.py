"""Durable native snapshots, bounded workers and authorization checkpoints."""

from __future__ import annotations

import inspect
import json
import time
from collections import Counter
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import anyio
import pytest
from pydantic import SecretStr

from shijhon.config import PlaylistSettings
from shijhon.downloads import Preparation
from shijhon.downloads.model import (
    CHANGED_MEANWHILE,
    MAX_ENTRIES,
    Authorization,
    ConnectionRequired,
    PreparationError,
    SignInRequired,
)
from shijhon.playlists.client import REFUSAL_HOLD, Refusals
from shijhon.playlists.model import (
    NEWER_SIGN_IN,
    NO_SAVED_SIGN_IN,
    REFUSED_FOR_NOW,
    Connection,
    PlaylistError,
    UpstreamUnavailable,
)
from shijhon.playlists.repository import Repository as PlaylistRepository
from shijhon.store import Store


class Client:
    def __init__(self, root: Path) -> None:
        self.owner = "owner-id"
        self.expired = False
        # The salted tokens Navidrome accepts now, when set (a password change replaces
        # them); None accepts every token.
        self.accepted: set[str] | None = None
        self.entries = ["owned", "new", "new", "other"]
        self.library = 1
        self.native = SimpleNamespace(library_id=1, song=self.song)
        self.root = root
        self.foreign = False
        # Tokens offered to "Navidrome", and its refusals as the real client keeps them.
        self.now = 1000.0
        self.refusals = Refusals(clock=lambda: self.now)
        self.checks: Counter[str] = Counter()
        self.gate: Any = None  # awaited with each token offered, before the answer
        # Navidrome's login limit, when set: once this many tokens were refused, every token
        # is refused, the right one included.
        self.limit: int | None = None
        self.failures = 0
        self.read_gate: Any = None  # awaited when a playlist is read, after the check

    def refused_lately(self, auth: Authorization) -> bool:
        return self.refusals.held(auth) is not None

    async def validate(self, auth: Authorization) -> None:
        if held := self.refusals.held(auth):
            raise held  # (not offered again within the minute)
        self.checks[auth.token.get_secret_value()] += 1
        if self.gate:
            await self.gate(auth)
        if self.expired or auth.user_id != self.owner:
            raise PlaylistError("fixed auth error")
        if self.limit is not None and self.failures >= self.limit:
            raise self.refusals.refused(auth)  # Navidrome's login limit holds: error 40
        if self.accepted is not None and auth.token.get_secret_value() not in self.accepted:
            self.failures += 1
            raise self.refusals.refused(auth)  # Navidrome's error 40
        self.refusals.accepted(auth)

    async def aclose(self) -> None:
        pass

    async def song(self, ident: str) -> dict[str, Any]:
        return {"id": ident, "libraryId": self.library, "path": ident}

    async def call(self, auth: Authorization, method: str, params: Any = ()) -> dict[str, Any]:
        await self.validate(auth)
        if method == "getSong":
            return {"song": {"id": dict(params)["id"]}}
        if method == "getPlaylists":
            return {
                "playlists": {
                    "playlist": [
                        {"id": "native-list", "owner": "admin", "name": "Handmade"},
                        {"id": "foreign", "owner": "someone-else", "name": "Other"},
                    ]
                }
            }
        raise AssertionError(method)

    async def playlist(self, auth: Authorization, ident: str) -> dict[str, Any]:
        await self.validate(auth)
        if self.read_gate:
            await self.read_gate()
        if self.foreign or ident not in ("native-list", "second-list"):
            raise PlaylistError("fixed foreign owner error")
        return {
            "id": ident,
            "name": "Handmade",
            "owner": "admin",
            "songCount": len(self.entries),
            "entry": [{"id": ident, "title": ident} for ident in self.entries],
        }


class Fetcher:
    def __init__(self, root: Path) -> None:
        self.engine = SimpleNamespace(
            layout=SimpleNamespace(
                library_root=root,
                absolute=lambda value: root / value,
            )
        )
        self.calls: Counter[str] = Counter()
        self.rows = {
            ident: {"state": "placeholder", "track_ref": None, "path": ident}
            for ident in ("new", "other")
        }
        self.fail: set[str] = set()
        self.started = anyio.Event()
        self.admitted = anyio.Event()
        self.admission: anyio.Event | None = None
        self.release: anyio.Event | None = None
        self.before_verify: Any = None
        self.changed = anyio.Event()

    async def settled(self, ident: str) -> dict[str, Any] | None:
        return self.rows.get(ident)

    async def ensure(
        self, song: str, user: str, *, bulk: bool, progress: Any, background: bool
    ) -> str | None:
        assert bulk and background and user == "admin"
        self.calls[song] += 1
        self.changed.set()
        self.changed = anyio.Event()
        self.started.set()
        if self.admission:
            await self.admission.wait()
        await progress("preparing")
        await progress("fetching")
        self.admitted.set()
        if self.release:
            await self.release.wait()
        if song in self.fail:
            return "private source detail must not be persisted"
        if self.before_verify:
            await self.before_verify()
        await progress("verifying")
        self.rows[song]["state"] = "delivered"
        (self.engine.layout.library_root / song).write_bytes(b"invented audio")
        return None


async def sign_in(service: Preparation, token: str, epoch: int | None = None) -> None:
    """A sign-in of the account: it saves its salted token for playlists, with Navidrome's
    token epoch (None: unknown)."""
    assert service.playlists is not None
    await service.playlists.repo.connect(
        Connection(
            user_id="owner-id",
            username="admin",
            token=SecretStr(token),
            salt=SecretStr("salt"),
            epoch=epoch,
        )
    )


@asynccontextmanager
async def world(tmp_path: Path, *, connected: bool = True) -> Any:
    store = await Store.open(tmp_path / "state")
    fetcher = Fetcher(tmp_path)
    service = Preparation(
        store,
        SimpleNamespace(socket=None, base_url="", library_id=1),
        fetcher,
        playlists=SimpleNamespace(repo=PlaylistRepository(store)),
    )
    await service.client.aclose()
    client = Client(tmp_path)
    service.client = client
    (tmp_path / "owned").write_bytes(b"owned audio")
    await sign_in(service, "invented-token")
    if connected:
        # Connect downloads takes the saved sign-in: no password anywhere.
        await service.connect("owner-id", "admin")
    try:
        yield service, client, fetcher
    finally:
        await service.aclose()
        await store.close()


async def drain(service: Preparation) -> None:
    while work := await service._claim():
        await service._work(*work)


def test_snapshot_deduplicates_and_reuses_owned_audio(tmp_path: Path) -> None:
    async def run() -> None:
        async with world(tmp_path) as (service, client, fetcher):
            assert [row["id"] for row in await service.playlists_for("owner-id", "admin")] == [
                "native-list"
            ]
            ident = await service.prepare("owner-id", "admin", "native-list")
            client.entries = ["unrequested"]  # native edits never expand a frozen batch
            await drain(service)
            batch = (await service.repo.batches("owner-id"))[0]
            assert batch["state"] == "complete"
            assert (batch["available"], batch["total"], batch["unique"]) == (4, 4, 3)
            assert fetcher.calls == {"new": 1, "other": 1}
            # The listing leaves the frozen snapshot out (it can hold an import's length).
            assert "snapshot" not in batch
            snapshot = (await service.repo.batch(ident, "owner-id"))["snapshot"]
            assert json.loads(snapshot) == ["owned", "new", "new", "other"]
            assert batch["id"] == ident
            assert (tmp_path / "owned").read_bytes() == b"owned audio"

    anyio.run(run)


def test_failed_retry_only_retries_failed_snapshot_songs(tmp_path: Path) -> None:
    async def run() -> None:
        async with world(tmp_path) as (service, _client, fetcher):
            fetcher.fail.add("new")
            ident = await service.prepare("owner-id", "admin", "native-list")
            await drain(service)
            batch = (await service.repo.batches("owner-id"))[0]
            assert batch["failed"] == 2 and batch["state"] == "finished"
            assert "private source" not in json.dumps(batch)
            fetcher.fail.clear()
            await service.action("owner-id", "admin", ident, "retry")
            await drain(service)
            assert fetcher.calls == {"new": 2, "other": 1}
            assert (await service.repo.batch(ident, "owner-id"))["state"] == "complete"

    anyio.run(run)


def test_cancel_stops_new_songs_and_keeps_active_audio(tmp_path: Path) -> None:
    async def run() -> None:
        async with world(tmp_path) as (service, client, fetcher):
            client.entries = ["new", "other"]
            fetcher.release = anyio.Event()
            ident = await service.prepare("owner-id", "admin", "native-list")
            work = await service._claim()
            assert work
            async with anyio.create_task_group() as group:
                group.start_soon(service._work, *work)
                await fetcher.admitted.wait()
                await service.action("owner-id", "admin", ident, "cancel")
                with pytest.raises(PreparationError, match="active songs"):
                    await service.disconnect("owner-id")
                assert await service._claim() is None
                fetcher.release.set()
            assert (await service.repo.batch(ident, "owner-id"))["state"] == "canceled"
            assert fetcher.calls == {"new": 1}
            await service.action("owner-id", "admin", ident, "resume")
            await drain(service)
            assert fetcher.calls == {"new": 1, "other": 1}

    anyio.run(run)


def test_cancel_waiting_claim_does_not_start_acquisition(tmp_path: Path) -> None:
    async def run() -> None:
        async with world(tmp_path) as (service, client, fetcher):
            client.entries = ["new"]
            fetcher.admission = anyio.Event()
            ident = await service.prepare("owner-id", "admin", "native-list")
            work = await service._claim()
            assert work
            async with anyio.create_task_group() as group:
                group.start_soon(service._work, *work)
                await fetcher.started.wait()
                await service.action("owner-id", "admin", ident, "cancel")
                fetcher.admission.set()
            batch = (await service.repo.batches("owner-id"))[0]
            assert batch["state"] == "canceled" and batch["failed"] == 0
            assert batch["items"][0]["state"] == "paused"
            assert not fetcher.admitted.is_set() and not (tmp_path / "new").exists()

    anyio.run(run)


def test_cancel_stops_a_song_waiting_again_after_a_rate_limited_attempt(tmp_path: Path) -> None:
    async def run() -> None:
        async with world(tmp_path) as (service, client, fetcher):
            client.entries = ["new"]
            waiting, canceled = anyio.Event(), anyio.Event()

            async def ensure(
                song: str, user: str, *, bulk: bool, progress: Any, background: bool
            ) -> str | None:
                assert background
                await progress("preparing")  # an attempt "too many requests" ended
                await progress("waiting")  # ... the song waits for that pause
                waiting.set()
                await canceled.wait()
                await progress("waiting")  # the scheduler's next word while it waits
                raise AssertionError("a canceled batch must stop a waiting song")

            fetcher.ensure = ensure  # type: ignore[method-assign]
            ident = await service.prepare("owner-id", "admin", "native-list")
            work = await service._claim()
            assert work
            async with anyio.create_task_group() as group:
                group.start_soon(service._work, *work)
                await waiting.wait()
                assert (await service.repo.batches("owner-id"))[0]["items"][0]["state"] == (
                    "waiting"
                )
                await service.action("owner-id", "admin", ident, "cancel")
                canceled.set()
            batch = (await service.repo.batches("owner-id"))[0]
            assert batch["state"] == "canceled" and batch["failed"] == 0
            assert batch["items"][0]["state"] == "paused"

    anyio.run(run)


def test_imported_length_playlists_prepare_in_bounded_reads(tmp_path: Path) -> None:
    async def run() -> None:
        async with world(tmp_path) as (service, client, fetcher):
            # Longer than the former fixed ceiling of 1,000 entries, with a repeat.
            client.entries = [f"song-{i}" for i in range(1500)] + ["song-0"]
            store = service.repo.store
            await store.execute(
                "INSERT INTO releases(ref,folder,album_id,title,artist,album_tags,data,created_at)"
                " VALUES ('demo:r','folder','album','Album','Artist','{}','{}',0)"
            )
            for song in ("song-10", "song-1200"):  # placeholders in two lookup rounds
                await store.execute(
                    "INSERT INTO placeholders(track_ref,release_ref,song_id,path,"
                    "placeholder_path,state,title,artist,album,duration_ms,disc,track,tags,"
                    "created_at) VALUES (?,'demo:r',?,?,?,'placeholder','T','A','Al',1000,1,1,"
                    "'{}',0)",
                    [f"demo:{song}", song, song, song],
                )
            ident = await service.prepare("owner-id", "admin", "native-list")
            refs = {
                row["song_id"]: row["track_ref"]
                for row in await store.fetchall(
                    "SELECT song_id,track_ref FROM audio_items WHERE track_ref IS NOT NULL"
                )
            }
            assert refs == {"song-10": "demo:song-10", "song-1200": "demo:song-1200"}
            batch = (await service.repo.batches("owner-id"))[0]
            assert batch["id"] == ident and (batch["total"], batch["unique"]) == (1501, 1500)
            assert len(batch["items"]) == 50 and batch["items"][-1]["song_id"] == "song-49"
            await store.execute("UPDATE audio_batches SET state='running' WHERE id=?", [ident])
            await service.repo.progress(ident, "song-1200", "fetching")
            await store.execute(
                "UPDATE audio_items SET state='failed',error='Unavailable'"
                " WHERE batch=? AND position BETWEEN 1300 AND 1350",
                [ident],
            )
            for i in range(20):
                await store.execute(
                    "INSERT INTO audio_batches(id,owner,generation,library_id,playlist_id,title,"
                    "snapshot,created,state)"
                    " VALUES (?,'owner-id','gen',1,?,'Next','[]',?,'queued')",
                    [str(i), str(i), time.time() + i],
                )
            first = (await service.repo.batches("owner-id"))[0]
            assert first["id"] == ident and first["batch_count"] == 21
            assert first["failed"] == 51 and first["active"][0]["position"] == 1200
            assert len(await service.repo.batches("owner-id", offset=20)) == 1
            assert not await service.repo.failures("other", ident, 0)
            assert len(await service.repo.failures("owner-id", ident, 0)) == 51
            last = await service.repo.failures("owner-id", ident, 50)
            assert len(last) == 1 and last[0]["position"] == 1350
            assert last[0]["error"] == "Unavailable"
            assert len(json.loads((await service.repo.batch(ident, "owner-id"))["snapshot"])) == (
                1501
            )
            # The limit is the installation's playlist import limit.
            assert service.playlists is not None
            service.playlists = SimpleNamespace(
                settings=PlaylistSettings(import_max_entries=1000), repo=service.playlists.repo
            )
            assert service.max_entries == 1000
            with pytest.raises(PreparationError, match="at most 1,000 entries"):
                await service.prepare("owner-id", "admin", "native-list")
            assert not fetcher.calls

    anyio.run(run)


def test_worker_pool_follows_live_global_capacity(tmp_path: Path) -> None:
    async def run() -> None:
        async with world(tmp_path) as (service, client, fetcher):
            client.entries = [f"new-{i}" for i in range(5)]
            fetcher.rows = {
                ident: {"state": "placeholder", "track_ref": None, "path": ident}
                for ident in client.entries
            }
            fetcher.bulk = SimpleNamespace(downloads=1)
            fetcher.release = anyio.Event()
            async with anyio.create_task_group() as group:
                group.start_soon(service.run)
                await anyio.sleep(0.01)
                await service.prepare("owner-id", "admin", "native-list")
                with anyio.fail_after(3):
                    while len(fetcher.calls) < 1:
                        await fetcher.changed.wait()
                assert len(fetcher.calls) == 1
                fetcher.bulk.downloads = 5
                service.notify()
                with anyio.fail_after(3):
                    while len(fetcher.calls) < 5:
                        await fetcher.changed.wait()
                assert len(fetcher.calls) == 5
                fetcher.release.set()
                group.cancel_scope.cancel()

    anyio.run(run)


@pytest.mark.parametrize("change", ["recreated", "expired", "library", "generation"])
def test_authorization_rechecked_after_wait_before_placement(tmp_path: Path, change: str) -> None:
    """Before the song is placed, its batch's authority is checked again. A changed sign-in
    or Downloads copy pauses the song and its batch until Resume, as the message says; a
    song that left the configured library fails."""

    async def run() -> None:
        async with world(tmp_path) as (service, client, fetcher):
            client.entries = ["new"]

            async def invalidate() -> None:
                if change == "recreated":
                    client.owner = "replacement-id"
                elif change == "expired":
                    client.expired = True
                elif change == "library":
                    client.library = 2
                else:
                    await service.repo.store.execute(
                        "UPDATE audio_owners SET generation='changed' WHERE id='owner-id'"
                    )

            fetcher.before_verify = invalidate
            await service.prepare("owner-id", "admin", "native-list")
            await drain(service)
            batch = (await service.repo.batches("owner-id"))[0]
            if change == "library":
                assert batch["failed"] == 1
            else:
                assert batch["state"] == "paused" and not batch["failed"]
                assert batch["items"][0]["state"] == "paused"
                assert "Resume" in batch["error"] or "Sign in again" in batch["error"]
            assert not (tmp_path / "new").exists()

    anyio.run(run)


def test_restart_reconciles_delivered_files_and_requires_resume(tmp_path: Path) -> None:
    async def run() -> None:
        async with world(tmp_path) as (service, client, fetcher):
            client.entries = ["new", "other"]
            ident = await service.prepare("owner-id", "admin", "native-list")
            await service.repo.progress(ident, "new", "verifying")
            await service.repo.store.execute(
                "INSERT INTO releases(ref,folder,album_id,title,artist,album_tags,data,created_at)"
                " VALUES ('demo:r','folder','album','Album','Artist','{}','{}',0)"
            )
            # Reconcile uses the authoritative engine table, never a remote URL.
            await service.repo.store.execute(
                "INSERT INTO placeholders(track_ref,release_ref,song_id,path,placeholder_path,"
                "state,title,artist,album,duration_ms,disc,track,tags,created_at)"
                " VALUES ('demo:t','demo:r','new','new','new','delivered',"
                " 'New','Artist','Album',1000,1,1,'{}',0)"
            )
            (tmp_path / "new").write_bytes(b"already committed")
            fetcher.rows["new"]["state"] = "delivered"
            await service.reconcile()
            assert await service._claim() is None
            batch = (await service.repo.batches("owner-id"))[0]
            assert batch["available"] == 1 and batch["state"] == "paused"
            await service.action("owner-id", "admin", ident, "resume")
            await drain(service)
            assert fetcher.calls == {"other": 1}

    anyio.run(run)


def test_owner_foreign_playlist_and_batch_bounds(tmp_path: Path) -> None:
    async def run() -> None:
        async with world(tmp_path) as (service, client, fetcher):
            client.foreign = True
            with pytest.raises(PreparationError, match="owned by your account"):
                await service.prepare("owner-id", "admin", "native-list")
            client.foreign = False
            client.entries = ["new"] * (MAX_ENTRIES + 1)
            with pytest.raises(PreparationError, match="at most"):
                await service.prepare("owner-id", "admin", "native-list")
            client.entries = ["new"]
            ident = await service.prepare("owner-id", "admin", "native-list")
            with pytest.raises(PreparationError, match="unavailable"):
                await service.action("foreign-owner", "admin", ident, "cancel")
            assert not fetcher.calls

    anyio.run(run)


def test_disconnect_tombstone_prevents_automatic_reuse(tmp_path: Path) -> None:
    async def run() -> None:
        async with world(tmp_path) as (service, _client, fetcher):
            await service.disconnect("owner-id")
            await sign_in(service, "later-token")
            with pytest.raises(ConnectionRequired, match="Connect"):
                await service.playlists_for("owner-id", "admin")
            with pytest.raises(ConnectionRequired, match="Connect"):
                await service.prepare("owner-id", "admin", "native-list")
            assert not await service.has_copy("owner-id")
            assert not fetcher.calls

    anyio.run(run)


async def saved_token(service: Preparation) -> str:
    row = await service.repo.owner("owner-id")
    assert row is not None
    return str(json.loads(row["authorization"])["token"]) if row["authorization"] else ""


def test_connect_takes_the_saved_sign_in_without_a_password(tmp_path: Path) -> None:
    async def run() -> None:
        async with world(tmp_path) as (service, client, fetcher):
            assert await saved_token(service) == "invented-token"
            assert "password" not in inspect.signature(service.connect).parameters
            await service.disconnect("owner-id")
            # A later sign-in does not undo a disconnect; Connect downloads does.
            await sign_in(service, "later-token")
            client.accepted = {"invented-token", "later-token"}
            with pytest.raises(ConnectionRequired, match="Connect them on the Downloads page"):
                await service.playlists_for("owner-id", "admin")
            await service.connect("owner-id", "admin")
            assert await saved_token(service) == "later-token"
            assert await service.playlists_for("owner-id", "admin")
            # Without a saved sign-in (forgotten playlist settings) only a sign-in helps.
            assert service.playlists is not None
            await service.playlists.repo.disconnect("owner-id", "admin")
            with pytest.raises(SignInRequired) as missing:
                await service.connect("owner-id", "admin")
            assert str(missing.value) == NO_SAVED_SIGN_IN
            # A saved sign-in Navidrome refuses is not saved for downloads.
            await sign_in(service, "stale-token")
            with pytest.raises(SignInRequired) as refused:
                await service.connect("owner-id", "admin")
            assert str(refused.value) == REFUSED_FOR_NOW
            assert await saved_token(service) == ""
            assert not fetcher.calls

    anyio.run(run)


def test_password_change_is_renewed_by_the_next_sign_in(tmp_path: Path) -> None:
    """After a password change Navidrome refuses the saved token: preparation pauses, the
    page says so, and the next sign-in's authorization is taken up at Resume without the
    password being asked again."""

    async def run() -> None:
        async with world(tmp_path) as (service, client, fetcher):
            client.entries = ["new", "other"]
            ident = await service.prepare("owner-id", "admin", "native-list")
            client.accepted = {"after-change"}  # the password changed in Navidrome
            client.checks.clear()
            # The worker never takes another authorization: it pauses (the song too).
            await drain(service)
            batch = await service.repo.batch(ident, "owner-id")
            assert batch["state"] == "paused" and batch["error"] == REFUSED_FOR_NOW
            assert not fetcher.calls
            # Refused once: it could be Navidrome's login limit, so "try again shortly".
            with pytest.raises(SignInRequired) as refused:
                await service.playlists_for("owner-id", "admin")
            assert str(refused.value) == REFUSED_FOR_NOW
            assert client.checks["invented-token"] == 1
            # Refused again a minute later: still only the same answer, which Navidrome's
            # login limit gives too, so the page still says to try again or sign in again.
            client.now += REFUSAL_HOLD
            with pytest.raises(SignInRequired) as stale:
                await service.action("owner-id", "admin", ident, "resume")
            assert str(stale.value) == REFUSED_FOR_NOW
            assert await saved_token(service) == "invented-token"
            # The person signs in with the new password. The page shows the playlists with
            # that sign-in and saves nothing; Resume takes it up.
            await sign_in(service, "after-change")
            assert await service.playlists_for("owner-id", "admin")
            assert await saved_token(service) == "invented-token"
            await service.action("owner-id", "admin", ident, "resume")
            assert await saved_token(service) == "after-change"
            await drain(service)
            assert (await service.repo.batch(ident, "owner-id"))["state"] == "complete"
            assert fetcher.calls == {"new": 1, "other": 1}
            assert client.checks["invented-token"] == 2

    anyio.run(run)


def test_a_working_authorization_stays_across_sign_ins(tmp_path: Path) -> None:
    """Each sign-in saves a new salted token; while preparation is under way the copy
    Navidrome still accepts is kept, so a sign-in does not pause it. With nothing under
    way, the next action takes up the newer sign-in without offering the copy."""

    async def run() -> None:
        async with world(tmp_path) as (service, client, _fetcher):
            client.entries = ["new"]
            ident = await service.prepare("owner-id", "admin", "native-list")
            generation = (await service.repo.owner("owner-id"))["generation"]
            await sign_in(service, "another-sign-in")
            client.accepted = {"invented-token", "another-sign-in"}
            assert await service.playlists_for("owner-id", "admin")
            async with service.changes:
                await service._connection("owner-id", "admin", adopt="session")
            assert await saved_token(service) == "invented-token"
            assert (await service.repo.owner("owner-id"))["generation"] == generation
            assert (await service.repo.batch(ident, "owner-id"))["state"] == "queued"
            await drain(service)
            client.checks.clear()
            await service.action("owner-id", "admin", ident, "resume")
            assert await saved_token(service) == "another-sign-in"
            assert client.checks["invented-token"] == 0

    anyio.run(run)


def test_a_changed_library_takes_the_saved_sign_in_again(tmp_path: Path) -> None:
    async def run() -> None:
        async with world(tmp_path) as (service, _client, _fetcher):
            await service.repo.store.execute(
                "UPDATE audio_owners SET library_id=7 WHERE id='owner-id'"
            )
            with pytest.raises(PreparationError, match="library changed"):
                await service.connection("owner-id", "admin")
            # The page shows the playlists and saves nothing; Prepare saves the change.
            assert await service.playlists_for("owner-id", "admin")
            assert (await service.repo.owner("owner-id"))["library_id"] == 7
            await service.prepare("owner-id", "admin", "native-list")
            assert (await service.repo.owner("owner-id"))["library_id"] == 1

    anyio.run(run)


@pytest.mark.parametrize("meanwhile", ["forget", "sign-in"])
@pytest.mark.parametrize("use", ["first", "renewal"])
def test_a_forget_or_sign_in_while_navidrome_is_asked_is_not_undone(
    tmp_path: Path, use: str, meanwhile: str
) -> None:
    """Downloads check a sign-in with Navidrome outside any transaction; a Forget (or
    another sign-in) in another tab meanwhile wins: nothing is saved, and after a Forget
    Downloads stay disconnected until Connect downloads, also across sign-ins."""

    async def run() -> None:
        async with world(tmp_path, connected=use == "renewal") as (service, client, fetcher):
            assert service.playlists is not None
            target = "invented-token"
            if use == "renewal":
                target = "after-change"
                client.accepted = {target}
                await sign_in(service, target)
            asked, done = anyio.Event(), anyio.Event()

            async def gate(auth: Authorization) -> None:
                if auth.token.get_secret_value() == target and not done.is_set():
                    asked.set()
                    await done.wait()

            client.gate = gate

            async def adopt() -> None:
                with pytest.raises(PreparationError, match="sign-in changed") as changed:
                    await service.prepare("owner-id", "admin", "native-list")
                assert not isinstance(changed.value, SignInRequired)

            async with anyio.create_task_group() as group:
                group.start_soon(adopt)
                await asked.wait()
                if meanwhile == "forget":
                    await service.playlists.repo.disconnect("owner-id", "admin")
                else:
                    await sign_in(service, "other-tab")
                done.set()
            client.gate, client.accepted = None, None
            assert not await service.repo.batches("owner-id")
            if meanwhile == "sign-in":  # (the next action takes up the newer sign-in)
                if use == "first":
                    assert await service.repo.owner("owner-id") is None
                else:
                    assert await saved_token(service) == "invented-token"
                return
            row = await service.repo.owner("owner-id")
            assert row is not None and row["authorization"] is None
            await sign_in(service, "next-sign-in")
            with pytest.raises(ConnectionRequired):
                await service.playlists_for("owner-id", "admin")
            with pytest.raises(ConnectionRequired):
                await service.prepare("owner-id", "admin", "native-list")
            await service.connect("owner-id", "admin")
            assert await saved_token(service) == "next-sign-in"
            assert not fetcher.calls

    anyio.run(run)


def test_a_forget_before_the_first_use_disconnects_downloads(tmp_path: Path) -> None:
    async def run() -> None:
        async with world(tmp_path, connected=False) as (service, client, _fetcher):
            assert service.playlists is not None
            assert await service.repo.owner("owner-id") is None
            await service.playlists.repo.disconnect("owner-id", "admin")
            row = await service.repo.owner("owner-id")
            assert row is not None and row["authorization"] is None
            await sign_in(service, "later-token")
            with pytest.raises(ConnectionRequired):
                await service.playlists_for("owner-id", "admin")
            with pytest.raises(ConnectionRequired):
                await service.prepare("owner-id", "admin", "native-list")
            assert not client.checks
            await service.connect("owner-id", "admin")
            assert await service.playlists_for("owner-id", "admin")

    anyio.run(run)


def test_a_page_load_saves_nothing(tmp_path: Path) -> None:
    """Showing Downloads (also after a refused form) takes up no sign-in and pauses
    nothing: the first use and a renewal are saved by Prepare, Resume or Retry."""

    async def run() -> None:
        async with world(tmp_path, connected=False) as (service, client, _fetcher):
            assert await service.playlists_for("owner-id", "admin")
            assert await service.repo.owner("owner-id") is None
            client.entries = ["new"]
            ident = await service.prepare("owner-id", "admin", "native-list")
            assert await saved_token(service) == "invented-token"
            before = await service.repo.owner("owner-id")
            client.accepted = {"after-change"}
            client.checks.clear()
            await sign_in(service, "after-change")
            assert await service.playlists_for("owner-id", "admin")
            assert await service.repo.owner("owner-id") == before
            assert (await service.repo.batch(ident, "owner-id"))["state"] == "queued"
            assert set(client.checks) == {"after-change"}  # (the copy is not offered)

    anyio.run(run)


def test_a_refused_copy_is_offered_to_navidrome_once_a_minute(tmp_path: Path) -> None:
    """Navidrome counts each refused check towards its login limit, which then refuses the
    right token too: a refused copy is not offered again for a minute, and a newer sign-in
    is checked without it."""

    async def run() -> None:
        async with world(tmp_path) as (service, client, _fetcher):
            client.entries = ["new"]
            ident = await service.prepare("owner-id", "admin", "native-list")
            client.accepted = {"after-change"}
            client.checks.clear()
            await drain(service)
            for _ in range(5):
                assert await service._claim() is None
                with pytest.raises(SignInRequired) as refused:
                    await service.playlists_for("owner-id", "admin")
                assert str(refused.value) == REFUSED_FOR_NOW
                with pytest.raises(SignInRequired):
                    await service.action("owner-id", "admin", ident, "resume")
            assert client.checks["invented-token"] == 1
            await sign_in(service, "after-change")
            assert await service.playlists_for("owner-id", "admin")
            await service.action("owner-id", "admin", ident, "resume")
            assert await saved_token(service) == "after-change"
            assert client.checks["invented-token"] == 1

    anyio.run(run)


def test_a_copy_from_before_a_password_change_is_not_offered_to_the_worker(
    tmp_path: Path,
) -> None:
    """A copy whose token epoch is lower than the saved sign-in's is from before a password
    change: the worker pauses its batch without offering it to Navidrome (each refused
    check counts towards Navidrome's login limit), and says to resume."""

    async def run() -> None:
        async with world(tmp_path, connected=False) as (service, client, fetcher):
            await sign_in(service, "invented-token", epoch=0)
            await service.connect("owner-id", "admin")
            client.entries = ["new"]
            ident = await service.prepare("owner-id", "admin", "native-list")
            client.accepted = {"after-change"}
            client.checks.clear()
            await sign_in(service, "after-change", epoch=1)
            assert await service._claim() is None
            batch = await service.repo.batch(ident, "owner-id")
            assert batch["state"] == "paused" and batch["error"] == NEWER_SIGN_IN
            assert not client.checks
            await service.action("owner-id", "admin", ident, "resume")
            assert await saved_token(service) == "after-change"
            assert client.checks == {"after-change": 2}  # (the resume, and the playlist read)
            await drain(service)
            assert (await service.repo.batch(ident, "owner-id"))["state"] == "complete"
            assert fetcher.calls == {"new": 1}

    anyio.run(run)


@pytest.mark.parametrize("epochs", [True, False])
def test_queued_work_at_navidromes_login_limit(tmp_path: Path, epochs: bool) -> None:
    """The password changes while a batch is queued and its copy was not checked yet, and
    Navidrome's login limit allows one more failed login. With token epochs, Prepare takes
    the newer sign-in first and works; without them (sign-ins saved before epochs were
    recorded) the copy is checked first, as a same-password sign-in must not pause queued
    work, and that last failed login makes Navidrome refuse the newer sign-in too."""

    async def run() -> None:
        async with world(tmp_path, connected=False) as (service, client, fetcher):
            await sign_in(service, "invented-token", epoch=0 if epochs else None)
            await service.connect("owner-id", "admin")
            client.entries = ["new"]
            queued = await service.prepare("owner-id", "admin", "native-list")
            client.accepted, client.limit = {"after-change"}, 1
            client.checks.clear()
            await sign_in(service, "after-change", epoch=1 if epochs else None)
            if not epochs:
                with pytest.raises(SignInRequired) as limited:
                    await service.prepare("owner-id", "admin", "second-list")
                assert str(limited.value) == REFUSED_FOR_NOW
                assert client.checks == {"invented-token": 1, "after-change": 1}
                return
            second = await service.prepare("owner-id", "admin", "second-list")
            assert client.checks["invented-token"] == 0
            assert await saved_token(service) == "after-change"
            # The new copy paused the queued batch until Resume; the new one is queued.
            assert (await service.repo.batch(queued, "owner-id"))["state"] == "paused"
            assert (await service.repo.batch(second, "owner-id"))["state"] == "queued"
            assert not fetcher.calls

    anyio.run(run)


@pytest.mark.parametrize("action", ["prepare", "resume"])
def test_a_forget_after_the_check_is_not_undone(tmp_path: Path, action: str) -> None:
    """A Forget in another tab after Downloads checked their authorization, while the
    playlist is read: no work is queued with it, and Downloads stay disconnected."""

    async def run() -> None:
        async with world(tmp_path) as (service, client, fetcher):
            assert service.playlists is not None
            client.entries = ["new"]
            ident = ""
            if action == "resume":
                ident = await service.prepare("owner-id", "admin", "native-list")
                await service.action("owner-id", "admin", ident, "cancel")
                assert (await service.repo.batch(ident, "owner-id"))["state"] == "canceled"
            reading, go = anyio.Event(), anyio.Event()

            async def gate() -> None:
                reading.set()
                await go.wait()

            client.read_gate = gate

            async def attempt() -> None:
                with pytest.raises(PreparationError) as changed:
                    if action == "prepare":
                        await service.prepare("owner-id", "admin", "native-list")
                    else:
                        await service.action("owner-id", "admin", ident, "resume")
                assert str(changed.value) == CHANGED_MEANWHILE

            async with anyio.create_task_group() as group:
                group.start_soon(attempt)
                await reading.wait()
                await service.playlists.repo.disconnect("owner-id", "admin")
                go.set()
            client.read_gate = None
            row = await service.repo.owner("owner-id")
            assert row is not None and row["authorization"] is None
            batches = await service.repo.batches("owner-id")
            if action == "prepare":
                assert not batches
            else:
                assert [b["state"] for b in batches] == ["canceled"]
            assert await service._claim() is None
            assert not fetcher.calls

    anyio.run(run)


def test_a_forget_without_a_saved_sign_in_still_disconnects_downloads(tmp_path: Path) -> None:
    """Forget on a session of an account with no saved sign-in here (as one from before
    sign-ins were saved) disconnects Downloads too, with the verified ID and name: a later
    sign-in does not connect them."""

    async def run() -> None:
        async with world(tmp_path, connected=False) as (service, client, _fetcher):
            assert service.playlists is not None
            await service.repo.store.execute("DELETE FROM playlist_owners WHERE id='owner-id'")
            await service.playlists.repo.disconnect("owner-id", "admin")
            row = await service.repo.owner("owner-id")
            assert row is not None and row["authorization"] is None
            assert row["username"] == "admin"
            await sign_in(service, "later-token")
            with pytest.raises(ConnectionRequired):
                await service.playlists_for("owner-id", "admin")
            with pytest.raises(ConnectionRequired):
                await service.prepare("owner-id", "admin", "native-list")
            assert not client.checks

    anyio.run(run)


def test_disconnect_works_while_navidrome_cannot_be_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Disconnect downloads, posted as a browser does, while Navidrome can't confirm the
    account: the signed-in session and its form token are enough, for the account's own
    copy only, and a form without its token is refused. While songs are being prepared the
    disconnect is refused, and the page says why."""
    import httpx

    from shijhon.access import AccessService, AccessUnavailable
    from shijhon.app import ShijhonApp
    from shijhon.dashboard.core import SESSION_COOKIE
    from shijhon.dashboard.downloads import DISCONNECT_REFUSED
    from tests.unit.test_agent_access_dashboard import _settings

    async def run() -> None:
        app = ShijhonApp(_settings(tmp_path))
        await app.startup()
        try:
            assert app.services is not None and app.services.downloads is not None
            downloads = app.services.downloads
            assert app.dashboard.sessions is not None
            cookie, session = await app.dashboard.sessions.create("listener", "listener-id")
            for owner in ("listener-id", "someone-else"):
                copy = Authorization(
                    user_id=owner, username=owner, token=SecretStr("t"), salt=SecretStr("s")
                )
                await downloads.repo.store.execute(
                    "INSERT INTO audio_owners(id,username,authorization,generation,library_id)"
                    " VALUES (?,?,?,'g',1)",
                    [owner, owner, copy.stored()],
                )
            asked = AsyncMock(side_effect=AccessUnavailable)
            monkeypatch.setattr(AccessService, "personal", asked)
            transport = httpx.ASGITransport(app.dashboard)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test", cookies={SESSION_COOKIE: cookie}
            ) as http:
                # A fresh load of the page says Navidrome gives no answer and offers the
                # disconnect, with the session's form token, and nothing else of the account.
                outage = await http.get("/shijhon/downloads")
                assert outage.status_code == 503
                assert 'action="/shijhon/downloads/disconnect"' in outage.text
                assert f'value="{session.csrf}"' in outage.text
                assert "Prepare a playlist" not in outage.text
                assert "Progress" not in outage.text
                asked.reset_mock()
                stale = await http.post("/shijhon/downloads/disconnect", data={"csrf": "stale"})
                assert stale.status_code == 403
                assert await downloads.has_copy("listener-id")
                downloads._active["listener-id"] += 1  # a song being prepared
                busy = await http.post("/shijhon/downloads/disconnect", data={"csrf": session.csrf})
                assert busy.headers["location"] == "/shijhon/downloads?disconnect=refused"
                assert await downloads.has_copy("listener-id")
                refused = await http.get(busy.headers["location"])
                assert refused.status_code == 503 and DISCONNECT_REFUSED in refused.text
                asked.reset_mock()
                downloads._active["listener-id"] -= 1
                done = await http.post("/shijhon/downloads/disconnect", data={"csrf": session.csrf})
                assert done.status_code == 303
                assert done.headers["location"] == "/shijhon/downloads"
                assert not await downloads.has_copy("listener-id")
                assert await downloads.has_copy("someone-else")
                assert asked.await_count == 0
                # The page itself is checked with Navidrome; with no copy left, it offers
                # nothing.
                gone = await http.get("/shijhon/downloads")
                assert gone.status_code == 503 and "/downloads/disconnect" not in gone.text
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
                signed_out = await http.post("/shijhon/downloads/disconnect", data={})
                assert "/sign-in" in signed_out.headers["location"]
            assert await downloads.has_copy("someone-else")
        finally:
            await app.shutdown()

    anyio.run(run)


@pytest.mark.parametrize("stage", ["claimed", "transfer"])
def test_a_claimed_song_never_offers_a_copy_from_before_a_password_change(
    tmp_path: Path, stage: str
) -> None:
    """The worker took a song up, then a sign-in saves a higher token epoch (the password
    changed). When the song gets its turn, or at its transfer's next stage, its copy is
    known to be from before the change: it is not offered to Navidrome (each refusal counts
    towards Navidrome's login limit), and the song and its batch pause for Resume instead
    of failing. Resume takes the newer sign-in."""

    async def run() -> None:
        async with world(tmp_path, connected=False) as (service, client, fetcher):
            await sign_in(service, "invented-token", epoch=0)
            await service.connect("owner-id", "admin")
            client.entries = ["new"]
            ident = await service.prepare("owner-id", "admin", "native-list")
            work = await service._claim()
            assert work is not None

            async def password_changed() -> None:
                client.accepted = {"after-change"}
                await sign_in(service, "after-change", epoch=1)
                client.checks.clear()

            if stage == "claimed":
                await password_changed()
                await service._work(*work)
            else:
                fetcher.admission = anyio.Event()
                async with anyio.create_task_group() as group:
                    group.start_soon(service._work, *work)
                    with anyio.fail_after(5):
                        await fetcher.started.wait()
                    await password_changed()
                    fetcher.admission.set()
            assert client.checks["invented-token"] == 0
            batch = (await service.repo.batches("owner-id"))[0]
            assert batch["state"] == "paused" and batch["error"] == NEWER_SIGN_IN
            assert batch["items"][0]["state"] == "paused" and not batch["failed"]
            assert not (tmp_path / "new").exists()
            await service.action("owner-id", "admin", ident, "resume")
            assert await saved_token(service) == "after-change"
            await drain(service)
            assert (await service.repo.batch(ident, "owner-id"))["state"] == "complete"
            assert client.checks["invented-token"] == 0

    anyio.run(run)


@pytest.mark.parametrize("waiting", ["worker", "prepare"])
def test_a_disconnect_never_waits_for_navidrome(tmp_path: Path, waiting: str) -> None:
    """Navidrome is slow to answer for one account, whose song (the worker) or Prepare
    waits for it. Another account's Disconnect downloads, which asks Navidrome nothing,
    completes at once meanwhile. A Prepare canceled while it waits leaves nothing held: the
    account's own disconnect completes too. A song whose check ends with Navidrome not
    answering pauses with its batch, for Resume."""

    async def run() -> None:
        async with world(tmp_path) as (service, client, _fetcher):
            client.entries = ["new"]
            other = Authorization(
                user_id="other-id", username="other", token=SecretStr("t"), salt=SecretStr("s")
            )
            await service.repo.store.execute(
                "INSERT INTO audio_owners(id,username,authorization,generation,library_id)"
                " VALUES ('other-id','other',?,'g',1)",
                [other.stored()],
            )
            if waiting == "worker":
                ident = await service.prepare("owner-id", "admin", "native-list")
            asked, answer = anyio.Event(), anyio.Event()

            async def slow(auth: Authorization) -> None:
                asked.set()
                await answer.wait()
                raise UpstreamUnavailable("Navidrome is temporarily unavailable.")

            client.gate = slow

            async def worker() -> None:
                while work := await service._claim():
                    await service._work(*work)

            async def prepare() -> None:
                await service.prepare("owner-id", "admin", "native-list")

            async with anyio.create_task_group() as group:
                group.start_soon(worker if waiting == "worker" else prepare)
                with anyio.fail_after(5):
                    await asked.wait()
                with anyio.fail_after(1):
                    await service.disconnect("other-id")
                assert not await service.has_copy("other-id")
                if waiting == "worker":
                    answer.set()
                else:
                    group.cancel_scope.cancel()
            if waiting == "prepare":
                client.gate = None
                with anyio.fail_after(1):
                    await service.disconnect("owner-id")
                assert not await service.has_copy("owner-id")
                return
            batch = await service.repo.batch(ident, "owner-id")
            assert batch["state"] == "paused" and "Navidrome is not answering" in batch["error"]
            items = (await service.repo.batches("owner-id"))[0]["items"]
            assert items[0]["state"] == "paused"

    anyio.run(run)

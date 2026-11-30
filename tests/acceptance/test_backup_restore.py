"""Backup sets and a practice restore, for real: the backup job beside a running Shijhon in
front of a real Navidrome, with demo catalog albums in the library as placeholders, an
owned album, a favorite and a playlist.

Shown: the job's set holds Shijhon's database, Navidrome's database and the placeholder
folder as of one moment, checked, while Shijhon paused its library writes for it; Shijhon
shows the outcome on Diagnostics; the practice restore installs the set into a scratch
copy, migrates Shijhon's database there, starts a throwaway Navidrome on it and finds the
favorite as its owner's, the playlist in its order and a placeholder's audio byte for
byte, without touching the installation; without a Navidrome it says it checked the files
only; a damaged set fails it; a backup beside albums being added still lines up; a
Shijhon that runs but does not answer on its channel gets no set.
"""

from __future__ import annotations

import hashlib
import shutil
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import anyio
import pytest

from shijhon import cli
from shijhon.backups import capture, control, job, lineup, practice, sets
from shijhon.catalog.model import CatalogRelease
from tests.conftest import NavidromeFactory
from tests.harness.dashboard import Browser
from tests.harness.delivery import DeliveryWorld, delivery_world
from tests.harness.engine import PLACEHOLDER_FOLDER, catalog_release
from tests.harness.library import Album, Track, write_album
from tests.harness.navidrome import ADMIN_PASSWORD, ADMIN_USER, navidrome_binary
from tests.harness.replay import Replay, fixture

KEPT = "album-twins-clean"  # in the library when the backup is made
OWNED = Album("B Owner", "B Owned Album", (Track("B Owned One", 1), Track("B Owned Two", 2)))


def item(name: str) -> str:
    return str(fixture(name)["path"]).split("/")[1]


@pytest.fixture(scope="module")
def world(
    navidrome_factory: NavidromeFactory, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[DeliveryWorld]:
    nd = navidrome_factory()
    write_album(nd.music, OWNED)
    nd.scan(full=True)
    # (A socket's path is limited to about 100 characters: Shijhon's state in a short folder.)
    short = Path(tempfile.mkdtemp(prefix="shb-", dir="/tmp"))
    try:
        with delivery_world(nd, short, catalog=Replay().catalog()) as w:
            yield w
    finally:
        shutil.rmtree(short, ignore_errors=True)


def release(world: DeliveryWorld, name: str) -> CatalogRelease:
    catalog = world.services.catalog
    assert catalog is not None
    return world.server.call(lambda: catalog.album(item(name)))


def placeholder_ids(world: DeliveryWorld) -> list[str]:
    async def ids() -> list[str]:
        rows = await world.services.store.fetchall("SELECT song_id FROM placeholders")
        return sorted(str(r["song_id"]) for r in rows)

    return world.server.call(ids)


def tree(folder: Path) -> dict[str, str]:
    return {
        p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(folder.rglob("*"))
        if p.is_file()
    }


@pytest.fixture(scope="module")
def made(world: DeliveryWorld, tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    world.materialize(release(world, KEPT))
    placeholders = placeholder_ids(world)
    owned = sorted(
        s["id"]
        for s in world.client().ok("search3", {"query": "B Owned", "songCount": "10"})[
            "searchResult3"
        ]["song"]
    )
    admin = world.client()
    admin.ok("star", {"id": placeholders[0]})
    admin.ok("star", {"id": owned[0]})
    admin.ok(
        "createPlaylist",
        [("name", "b-list"), ("songId", placeholders[3]), ("songId", owned[1]),
         ("songId", placeholders[1])],
    )  # fmt: skip
    folder = tmp_path_factory.mktemp("backups")
    result = job.run_once(world.app.configured, world.nd.data / "navidrome.db", folder)
    return {"set": result.path, "manifest": result.manifest, "folder": folder,
            "placeholders": placeholders, "digest": result.digest}  # fmt: skip


def test_the_job_s_set_holds_the_whole_set_checked_and_shijhon_shows_it(
    world: DeliveryWorld, made: dict[str, Any]
) -> None:
    manifest = made["manifest"]
    assert manifest.state == sets.PAUSED and manifest.paused_seconds < 5
    assert manifest.counts["placeholders"] == len(made["placeholders"])
    assert manifest.counts["favorites"] == 2 and manifest.counts["playlists"] == 1
    held = {e.path.removeprefix("placeholders/") for e in manifest.placeholders()}
    assert held == set(tree(world.nd.music / PLACEHOLDER_FOLDER))
    assert sets.check(made["set"])[1] == []
    assert not (made["set"] / "navidrome-password").exists()
    # The outcome, as Shijhon keeps it, and on Diagnostics.
    last = control.read_last(world.app.configured.state_dir)
    assert last is not None and last.ok and last.name == made["set"].name
    assert last.digest == made["digest"]
    browser = Browser(world.server.base_url)
    try:
        assert browser.sign_in(ADMIN_USER, ADMIN_PASSWORD).status_code == 303
        page = browser.get("diagnostics").text
        assert 'id="backups-title"' in page and made["set"].name in page
    finally:
        browser.close()


def test_the_practice_restore_completes_without_touching_the_installation(
    world: DeliveryWorld, made: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(practice.LOOPBACK, "1")  # (a Mac: docs/development.md)
    before = (tree(world.nd.music), tree(world.app.configured.state_dir / "backups")
              if (world.app.configured.state_dir / "backups").exists() else {})  # fmt: skip
    result = practice.practice(made["set"], navidrome=navidrome_binary(), work=tmp_path)
    assert result.outcome == practice.COMPLETED, result.problems
    said = "\n".join(result.checked)
    assert "migrated" in said or "opened at schema" in said
    assert "is admin's favorite" in said
    assert "has its 3 songs, in order" in said
    assert "byte for byte" in said and "one of your own songs" in said
    assert "libraries point into the scratch folder only" in said
    assert tree(world.nd.music) == before[0] and list(tmp_path.iterdir()) == []


def test_without_a_navidrome_it_checked_the_files_only(
    made: dict[str, Any], tmp_path: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    monkeypatch.setenv("PATH", str(tmp_path))  # (no navidrome program on it)
    with pytest.raises(SystemExit) as ended:
        cli.main(["practice-restore", str(made["set"]), "--work", str(tmp_path)])
    assert ended.value.code == 3
    assert "checked the files only" in capsys.readouterr().out


def test_a_damaged_set_fails_the_practice_restore(made: dict[str, Any], tmp_path: Path) -> None:
    copy = tmp_path / made["set"].name
    shutil.copytree(made["set"], copy)
    first = made["manifest"].placeholders()[0]
    damaged = copy / first.path
    damaged.chmod(0o600)
    damaged.write_bytes(damaged.read_bytes()[:-1] + b"\x00")
    result = practice.practice(copy, navidrome=None, work=tmp_path)
    assert result.outcome == practice.FAILED
    assert any(first.path in p for p in result.problems)


def test_a_backup_beside_albums_being_added_still_lines_up(
    world: DeliveryWorld, made: dict[str, Any]
) -> None:
    errors: list[BaseException] = []

    def adding() -> None:
        try:
            for n in range(4):
                world.materialize(catalog_release(f"bx-{n}", f"BX {n}", "BX Artist", 2))
        except BaseException as exc:  # (said below)
            errors.append(exc)

    writer = threading.Thread(target=adding)
    writer.start()
    result = job.run_once(world.app.configured, world.nd.data / "navidrome.db", made["folder"])
    writer.join(timeout=300)
    assert not errors
    manifest, wrong = sets.check(result.path)
    assert wrong == [] and manifest.state == sets.PAUSED
    # Unchanged files shared with the set before, after their check.
    assert manifest.linked > 0
    found = lineup.check(
        result.path / sets.SHIJHON_DATABASE,
        result.path / sets.NAVIDROME_DATABASE,
        result.path / sets.PLACEHOLDERS,
        placeholder_folder=PLACEHOLDER_FOLDER,
        library_id=1,
    )
    assert found.problems == []


def test_a_running_shijhon_that_does_not_answer_gets_no_set(
    world: DeliveryWorld, made: dict[str, Any], tmp_path: Path
) -> None:
    socket = world.app.configured.state_dir / control.SOCKET
    aside = socket.with_name("aside.sock")
    socket.rename(aside)
    try:
        with pytest.raises(capture.BackupFailed, match="does not answer"):
            job.run_once(world.app.configured, world.nd.data / "navidrome.db", tmp_path / "b")
    finally:
        aside.rename(socket)
    assert sets.sets_in(tmp_path / "b") == []
    status = job.read_status(tmp_path / "b")
    assert status is not None and not status.ok


def test_a_granted_pause_holds_an_album_s_addition_until_it_ends(world: DeliveryWorld) -> None:
    """The fence as the job sees it: while the pause is held, adding an album waits."""
    import time

    state = world.app.configured.state_dir
    finished: list[float] = []

    def adding() -> None:
        world.materialize(catalog_release("bp-held", "BP Held", "BP Artist", 1))
        finished.append(time.monotonic())

    sock = control.connect(state)
    with sock, control.paused(sock):
        writer = threading.Thread(target=adding)
        writer.start()
        time.sleep(1.0)
        assert finished == []  # (held back)
        released = time.monotonic()
    writer.join(timeout=60)
    assert finished and finished[0] >= released


def first_audio(world: DeliveryWorld, song_id: str) -> float:
    """Seconds to a song's first bytes through Shijhon."""
    import time

    client = world.client()
    started = time.monotonic()
    answer = client.request("stream", {"id": song_id}, stream=True)
    try:
        assert answer.status_code == 200
        next(answer.iter_bytes())
    finally:
        answer.close()
    took = time.monotonic() - started
    client.close()
    return took


def test_a_delivered_song_plays_at_once_while_a_pause_is_held(
    world: DeliveryWorld, tmp_path: Path
) -> None:
    """Plays never wait for a backup: serving audio already in place takes no write."""
    import time

    from tests.harness.library import frequency_for, tone

    result = world.materialize(catalog_release("bd-play", "BD Play", "BD Artist", 1))
    song_id = next(iter(result.created.values()))
    audio = tmp_path / "delivered.flac"
    shutil.copyfile(tone(frequency_for("bd-play"), 3, "flac"), audio)
    engine = world.services.engine
    world.server.call(lambda: engine.replace_with_delivered(song_id, audio))
    usual = min(first_audio(world, song_id) for _ in range(3))
    sock = control.connect(world.app.configured.state_dir)
    with sock, control.paused(sock):
        started = time.monotonic()
        during = first_audio(world, song_id)
        assert time.monotonic() - started < 2.0
    assert during < usual + 0.5, (usual, during)


def test_the_stale_cover_sweep_waits_for_a_pause(world: DeliveryWorld) -> None:
    import time

    engine = world.services.engine
    staging = engine.layout.staging
    staging.mkdir(exist_ok=True)
    stale = staging / "removing-stale.jpg"
    stale.write_bytes(b"an invented cover")
    done: list[float] = []

    def sweeping() -> None:
        world.server.call(engine.repair_removals)
        done.append(time.monotonic())

    sock = control.connect(world.app.configured.state_dir)
    with sock, control.paused(sock):
        thread = threading.Thread(target=sweeping)
        thread.start()
        time.sleep(1.0)
        assert stale.exists() and done == []  # (held back)
        released = time.monotonic()
    thread.join(60)
    assert done and done[0] >= released and not stale.exists()


def test_the_cover_sweep_never_runs_beside_a_removal_setting_a_cover_aside(
    world: DeliveryWorld,
) -> None:
    """A removal holds the covers' lock while it sets its cover aside; the sweep, which
    decides which covers are left over, waits for it, and so never takes a cover a removal
    may still put back."""
    import time

    engine = world.services.engine
    staging = engine.layout.staging
    staging.mkdir(exist_ok=True)
    stale = staging / "removing-left-over.jpg"
    stale.write_bytes(b"an invented cover")
    holding = threading.Event()
    release = threading.Event()
    done: list[float] = []

    async def removal() -> None:  # (as ``_take_out`` holds it)
        async with engine._covers:
            holding.set()
            await anyio.to_thread.run_sync(release.wait)

    def sweeping() -> None:
        world.server.call(engine.repair_removals)
        done.append(time.monotonic())

    async def start() -> None:
        world.app.spawn(removal)

    world.server.call(start)
    assert holding.wait(10)
    thread = threading.Thread(target=sweeping)
    thread.start()
    time.sleep(0.5)
    assert done == [] and stale.exists()  # (waits for the removal)
    release.set()
    thread.join(60)
    assert done and not stale.exists()

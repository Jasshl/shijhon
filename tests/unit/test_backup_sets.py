"""Backup sets (``shijhon.backups``) without Navidrome running: the pause and its channel,
what a set holds and refuses, the manifest's checks, the reuse of a set before, pruning.
(With a real Navidrome: ``tests/acceptance/test_backup_restore.py``, and stops in suite R.)
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import stat
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path

import anyio
import pytest

from shijhon.backups import capture, control, sets
from shijhon.locks import Pause
from shijhon.store.db import prepare_database

# --- the pause ------------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_pause_waits_for_work_under_way_and_holds_new_work_until_it_ends() -> None:
    pause = Pause()
    order: list[str] = []
    started = anyio.Event()
    release = anyio.Event()

    async def long_work() -> None:
        async with pause.working():
            started.set()
            await release.wait()
            order.append("long work ended")

    async def pausing() -> None:
        async with pause.paused(wait=5) as held:
            assert held
            order.append("paused")
            await anyio.sleep(0.05)
            order.append("pause ends")

    async def new_work() -> None:
        async with pause.working():
            order.append("new work")

    async with anyio.create_task_group() as group:
        group.start_soon(long_work)
        await started.wait()
        group.start_soon(pausing)
        await anyio.sleep(0.02)
        async with pause.working():  # (work that starts while the pause waits goes on)
            order.append("work while waiting")
        release.set()
        while not pause.active:  # noqa: ASYNC110 - the pause has no event of its own
            await anyio.sleep(0.001)
        group.start_soon(new_work)
    assert order == ["work while waiting", "long work ended", "paused", "pause ends", "new work"]


@contextlib.contextmanager
def served(tmp_path: Path, pause: Pause) -> Iterator[Path]:
    """Shijhon's backup channel, served in a thread of its own."""
    # (A socket's path is limited to about 100 characters: a short folder of its own.)
    state = Path(tempfile.mkdtemp(prefix="shb-", dir="/tmp"))
    stop = threading.Event()

    def run() -> None:
        async def main() -> None:
            async with anyio.create_task_group() as group:
                group.start_soon(control.Control(state, pause).run)
                while not stop.is_set():  # noqa: ASYNC110 - a thread's event, not anyio's
                    await anyio.sleep(0.02)
                group.cancel_scope.cancel()

        anyio.run(main)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    for _ in range(500):  # (until it listens: its path is there a moment before)
        try:
            control.connect(state).close()
            break
        except control.Unreachable:
            anyio.run(anyio.sleep, 0.01)
    try:
        yield state
    finally:
        stop.set()
        thread.join(5)
        shutil.rmtree(state, ignore_errors=True)


def test_the_channel_holds_writes_until_resume_and_ends_with_the_connection(
    tmp_path: Path,
) -> None:
    pause = Pause()
    with served(tmp_path, pause) as state:
        sock = control.connect(state)
        with sock, control.paused(sock) as held:
            assert pause.active and held.pause
            # A second pause meanwhile: busy.
            other = control.connect(state)
            with other, pytest.raises(control.PauseFailed, match="busy"), control.paused(other):
                pass
        assert held.seconds >= 0 and not pause.active
        # A job that dies mid-pause: its connection ends, and so does the pause.
        sock = control.connect(state)
        control._ask(sock, {"op": "pause"}, 10)
        assert pause.active
        sock.close()
        for _ in range(200):
            if not pause.active:
                break
            anyio.run(anyio.sleep, 0.01)
        assert not pause.active


def test_a_pause_that_runs_out_does_not_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(control, "MAX_SECONDS", 0.2)
    pause = Pause()
    with served(tmp_path, pause) as state:
        sock = control.connect(state)
        with sock, pytest.raises(control.PauseFailed, match="expired"), control.paused(sock):
            anyio.run(anyio.sleep, 0.5)
            assert not pause.active  # (writes went on when it ran out)


def test_the_outcome_is_kept_without_what_it_should_not_hold(tmp_path: Path) -> None:
    with served(tmp_path, Pause()) as state:
        outcome = control.Outcome(True, 1.0, "manual", "", "shijhon-backup-x", 5, 5, "ab" * 32)
        assert control.report(state, outcome)
        sock = control.connect(state)
        with sock:
            control._ask(sock, {"op": "result", "ok": "yes", "at": 2, "message": "a\x00b",
                                "secret": "never kept"}, 5)  # fmt: skip
        kept = json.loads((state / control.LAST).read_text())
        assert kept["ok"] is False and kept["message"] == "a?b" and "secret" not in kept
        assert stat.S_IMODE((state / control.LAST).stat().st_mode) == 0o600


# --- sets -----------------------------------------------------------------------------


def navidrome_db(path: Path, songs: list[tuple[str, str]]) -> Path:
    """A database with the tables of Navidrome's that a set's checks read."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE media_file (id, path, missing, library_id);"
        "CREATE TABLE user (id, user_name, is_admin);"
        "CREATE TABLE annotation (item_id, item_type, user_id, starred, starred_at, play_count);"
        "CREATE TABLE playlist (id, name, owner_id, rules);"
        "CREATE TABLE playlist_tracks (id, playlist_id, media_file_id);"
        "INSERT INTO user VALUES ('u1', 'owner', 1);"
    )
    conn.executemany("INSERT INTO media_file VALUES (?, ?, 0, 1)", songs)
    conn.commit()
    conn.close()
    return path


def plan(tmp: Path, **more: object) -> capture.Plan:
    library = tmp / "music"
    (library / "_shijhon" / "Artist" / "Album").mkdir(parents=True, exist_ok=True)
    database = tmp / "state" / "shijhon.sqlite3"
    database.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not database.exists():
        prepare_database(database, snapshot=False)
    nd = tmp / "navidrome" / "navidrome.db"
    if not nd.exists():
        navidrome_db(nd, [("o1", "Owner/Song.flac")])

    @contextlib.contextmanager
    def hold() -> Iterator[control.Held]:
        yield control.Held("test")

    return capture.Plan(
        database, nd, library, "_shijhon", tmp / "backups", hold,
        state=sets.STOPPED, **more,  # type: ignore[arg-type]
    )  # fmt: skip


def cover(p: capture.Plan, data: bytes = b"an invented cover") -> Path:
    path = p.placeholders / "Artist" / "Album" / "cover.jpg"
    path.write_bytes(data)
    os.utime(path, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    return path


def test_a_set_holds_the_three_parts_and_the_configuration_but_no_password(
    tmp_path: Path,
) -> None:
    config = tmp_path / "shijhon.toml"
    config.write_text('state_dir = "/data"\n')
    p = plan(tmp_path, configuration=config)
    cover(p)
    old = os.umask(0o022)
    try:
        made = capture.make(p)
    finally:
        os.umask(old)
    manifest, wrong = sets.check(made.path)
    assert wrong == [] and manifest.state == sets.STOPPED
    names = sorted(e.path for e in manifest.files)
    assert names == ["navidrome.db", "placeholders/Artist/Album/cover.jpg", "shijhon.sqlite3",
                     "shijhon.toml"]  # fmt: skip
    held = made.path / "placeholders/Artist/Album/cover.jpg"
    assert held.stat().st_mtime_ns == 1_700_000_000_000_000_000
    # Readable by its owner only, from creation, whatever the mask.
    for path in [made.path, *made.path.rglob("*")]:
        assert stat.S_IMODE(path.stat().st_mode) & 0o077 == 0, path
    readme = (made.path / sets.README).read_text()
    assert "password file" in readme and "hard links" in readme


def test_a_damaged_or_changed_file_is_never_taken_from_the_set_before(tmp_path: Path) -> None:
    p = plan(tmp_path)
    live = cover(p, b"AAAA")
    first = capture.make(p, now=lambda: 1000.0)
    # Unchanged: shared (checked); the copy before damaged: copied again from the source.
    second = capture.make(p, now=lambda: 2000.0)
    assert second.manifest.linked == 1
    (first.path / "placeholders/Artist/Album/cover.jpg").chmod(0o600)
    os.unlink(second.path / "placeholders/Artist/Album/cover.jpg")
    (first.path / "placeholders/Artist/Album/cover.jpg").write_bytes(b"BBBB")
    os.utime(first.path / "placeholders/Artist/Album/cover.jpg", ns=(1, 1))
    third = capture.make(p, now=lambda: 3000.0)
    assert sets.check(third.path)[1] == [] and third.manifest.linked == 0
    # The live file rewritten with the same size and time: copied, not linked.
    live.write_bytes(b"CCCC")
    os.utime(live, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    fourth = capture.make(p, now=lambda: 4000.0)
    assert (fourth.path / "placeholders/Artist/Album/cover.jpg").read_bytes() == b"CCCC"
    assert sets.check(fourth.path)[1] == []


def test_the_check_names_missing_changed_extra_and_outside_files(tmp_path: Path) -> None:
    p = plan(tmp_path)
    (p.placeholders / "Artist" / "Album" / "a.txt").write_text("one")
    (p.placeholders / "Artist" / "Album" / "b.txt").write_text("two")
    made = capture.make(p)
    root = made.path / "placeholders/Artist/Album"
    for name in ("a.txt", "b.txt"):
        (root / name).chmod(0o600)
    (root / "a.txt").unlink()
    (root / "b.txt").write_text("TWO")
    (made.path / "placeholders/stray.txt").write_text("x")
    _, wrong = sets.check(made.path)
    assert "placeholders/Artist/Album/a.txt: missing" in wrong
    assert any("b.txt: its contents differ" in line for line in wrong)
    assert "placeholders/stray.txt: not in the manifest" in wrong
    manifest = json.loads((made.path / sets.MANIFEST).read_text())
    for bad in ({"placeholder_folder": "../outside"},
                {"files": [{"path": "../../etc/x", "size": 1, "sha256": "0" * 64}]}):  # fmt: skip
        with pytest.raises(sets.SetError, match=r"outside|not a folder"):
            sets.parse(json.dumps({**manifest, **bad}))
    # A link on the way is never followed.
    (made.path / "placeholders/Artist").rename(made.path / "elsewhere")
    (made.path / "placeholders/Artist").symlink_to(made.path / "elsewhere")
    _, wrong = sets.check(made.path)
    assert any("a link on the way" in line for line in wrong)


def test_only_automatic_sets_beyond_the_newest_ones_are_removed(tmp_path: Path) -> None:
    p = plan(tmp_path)
    by_hand = capture.make(p, now=lambda: 1000.0)
    p.trigger = sets.SCHEDULED
    made = [capture.make(p, now=lambda n=n: 2000.0 + n) for n in range(4)]
    assert sets.prune(p.folder, 2, newest=made[0].path) == []  # (not the newest: nothing)
    assert sets.prune(p.folder, 2, newest=made[3].path) == [made[0].path, made[1].path]
    assert [f.path for f in sets.sets_in(p.folder)] == [by_hand.path, made[2].path, made[3].path]


def test_nothing_is_begun_without_room_a_part_or_a_folder_of_its_own(tmp_path: Path) -> None:
    p = plan(tmp_path)
    with pytest.raises(capture.BackupFailed, match="not enough free space") as refused:
        capture.make(p, free=lambda _: 1024)
    assert refused.value.kind == "no_room"
    inside = plan(tmp_path)
    inside.folder = inside.placeholders / "backups"
    with pytest.raises(capture.BackupFailed, match="overlaps the music folder"):
        capture.make(inside)
    p.navidrome_db.unlink()
    with pytest.raises(capture.BackupFailed, match="no Navidrome's database"):
        capture.make(p)
    assert sets.sets_in(p.folder) == []


def test_records_and_files_that_disagree_are_not_published(tmp_path: Path) -> None:
    p = plan(tmp_path)
    # An audio file nobody recorded, in the placeholder folder.
    (p.placeholders / "Artist" / "Album" / "stray.flac").write_bytes(b"fLaC")
    with pytest.raises(capture.BackupFailed, match="do not agree") as refused:
        capture.make(p)
    assert refused.value.kind == "again"
    assert sets.sets_in(p.folder) == [] and not any(
        x.name.endswith(".partial") for x in p.folder.iterdir()
    )
    # The files of a write a stop left (pending, no row): recorded, and the set counts.
    conn = sqlite3.connect(p.database)
    conn.execute(
        "INSERT INTO pending_placeholders VALUES ('test:x', 'Artist/Album', ?, 0, 0, 1.0)",
        [json.dumps(["_shijhon/Artist/Album/stray.flac"])],
    )
    conn.commit()
    conn.close()
    made = capture.make(p)
    assert (
        len(made.manifest.differences) == 1
        and "a start takes it out again" in (made.manifest.differences[0])
    )


def test_one_backup_at_a_time(tmp_path: Path) -> None:
    p = plan(tmp_path)
    entered = threading.Event()
    release = threading.Event()

    @contextlib.contextmanager
    def slow() -> Iterator[control.Held]:
        entered.set()
        release.wait(10)
        yield control.Held("test")

    first = plan(tmp_path)
    first.hold = slow
    thread = threading.Thread(target=capture.make, args=(first,))
    thread.start()
    entered.wait(10)
    try:
        with pytest.raises(capture.BackupFailed, match="another backup") as refused:
            capture.make(p)
        assert refused.value.kind == "busy"
    finally:
        release.set()
        thread.join(30)


def test_a_set_copies_the_databases_as_of_its_moment(tmp_path: Path) -> None:
    p = plan(tmp_path)

    def late(step: str) -> None:
        if step == "held":
            return
        if step == "databases":
            return

    @contextlib.contextmanager
    def hold() -> Iterator[control.Held]:
        yield control.Held("test")
        # (After the moment: a commit the copy must not hold.)
        conn = sqlite3.connect(p.database)
        conn.execute("INSERT INTO saved_settings VALUES ('fill', 'late', '1', 1.0, 'admin')")
        conn.commit()
        conn.close()

    p.hold = hold
    p.step = late
    made = capture.make(p)
    with contextlib.closing(sqlite3.connect(made.path / sets.SHIJHON_DATABASE)) as copy:
        assert copy.execute("SELECT COUNT(*) FROM saved_settings").fetchone()[0] == 0


def record_placeholder(p: capture.Plan, path: str, state: str = "delivered") -> None:
    """A release with one placeholder row in Shijhon's database, and its song in
    Navidrome's, at ``path`` - without its file."""
    conn = sqlite3.connect(p.database)
    conn.execute(
        "INSERT INTO releases (ref, folder, album_id, title, artist, album_tags, data,"
        " created_at) VALUES ('test:r', 'Artist/Album', 'al1', 'Album', 'Artist', '{}', '{}', 1)"
    )
    conn.execute(
        "INSERT INTO placeholders (song_id, path, placeholder_path, track_ref, release_ref,"
        " title, artist, album, duration_ms, disc, track, tags, state, created_at)"
        " VALUES ('s1', ?, ?, 'test:t1', 'test:r', 'T', 'A', 'Album', 1000, 1, 1, '{}', ?, 1)",
        [path, path, state],
    )
    conn.commit()
    conn.close()
    nd = sqlite3.connect(p.navidrome_db)
    nd.execute("INSERT INTO media_file VALUES ('s1', ?, 0, 1)", [path])
    nd.commit()
    nd.close()


def test_a_recorded_song_without_its_file_is_never_published(tmp_path: Path) -> None:
    """Whatever a start might do about it - a backup of its swap in the staging folder
    included - a set without a recorded song's file does not count."""
    p = plan(tmp_path)
    record_placeholder(p, "_shijhon/Artist/Album/1-01 T.m4a")
    staging = p.placeholders / ".staging"
    staging.mkdir()
    (staging / "backup-s1.flac").write_bytes(b"not a usable copy")
    with pytest.raises(capture.BackupFailed, match="without their file") as refused:
        capture.make(p)
    assert refused.value.kind == "again" and sets.sets_in(p.folder) == []


def test_the_set_needs_its_placeholders_folder_and_takes_any_folder_name(
    tmp_path: Path,
) -> None:
    p = plan(tmp_path)
    made = capture.make(p)
    shutil.rmtree(made.path / sets.PLACEHOLDERS)
    _, wrong = sets.check(made.path)
    assert any("placeholders/: missing" in line for line in wrong)
    manifest = json.loads((made.path / sets.MANIFEST).read_text())
    assert sets.parse(json.dumps({**manifest, "placeholder_folder": "placeholders"}))


def test_a_stopped_shijhon_without_its_lock_file_is_refused(tmp_path: Path) -> None:
    from shijhon.backups import job
    from shijhon.config import load_settings

    p = plan(tmp_path)
    settings = load_settings(None, state_dir=p.database.parent)
    p.hold = job._locked(settings)
    with pytest.raises(capture.BackupFailed, match=r"lock file .* is missing"):
        capture.make(p)
    (p.database.parent / "shijhon.sqlite3.lock").touch()
    assert sets.check(capture.make(p).path)[1] == []


def test_a_refused_folder_gets_nothing_written(tmp_path: Path) -> None:
    from shijhon.backups import job
    from shijhon.config import load_settings

    p = plan(tmp_path)
    (p.database.parent / "shijhon.sqlite3.lock").touch()
    settings = load_settings(
        None,
        state_dir=p.database.parent,
        navidrome={"library_path": p.library_root},
    )
    inside = p.placeholders / "backups"
    with pytest.raises(capture.BackupFailed, match="overlaps"):
        job.run_once(settings, p.navidrome_db, inside)
    assert not inside.exists() and not (p.placeholders / sets.STATUS).exists()


def test_the_room_asked_for_is_the_databases_own_not_their_wal(tmp_path: Path) -> None:
    p = plan(tmp_path)
    conn = sqlite3.connect(p.database)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA wal_autocheckpoint = 0")
    for n in range(300):
        conn.execute("INSERT OR REPLACE INTO saved_settings VALUES ('x', 'y', ?, 1, 'a')", [str(n)])
        conn.commit()
    wal = p.database.with_name(p.database.name + "-wal").stat().st_size
    logical = capture._logical(p.database)
    assert wal > logical
    budget = logical + p.navidrome_db.stat().st_size + capture.MARGIN + 4 * 1024 * 1024
    assert capture.make(p, free=lambda _: budget)
    conn.close()


def test_a_database_this_shijhon_cannot_read_is_a_failure(tmp_path: Path) -> None:
    p = plan(tmp_path)
    nd = sqlite3.connect(p.navidrome_db)
    nd.executescript("DROP TABLE annotation; CREATE TABLE annotation (other);")
    nd.close()
    with pytest.raises(capture.BackupFailed, match="not one this Shijhon can read"):
        capture.make(p)


def test_an_idle_or_failed_connection_leaves_the_channel_serving(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(control, "FIRST_SECONDS", 0.2)
    pause = Pause()
    with served(tmp_path, pause) as state:
        idle = control.connect(state)
        anyio.run(anyio.sleep, 0.5)  # (it said nothing: that connection ends)
        idle.close()
        (state / control.LAST).mkdir()  # (the outcome cannot be written)
        assert not control.report(state, control.Outcome(True, 5.0))
        (state / control.LAST).rmdir()
        sock = control.connect(state)
        with sock, control.paused(sock):
            assert pause.active
        # A later outcome is kept, an older one does not replace it.
        assert control.report(state, control.Outcome(True, 10.0, name="new"))
        control.report(state, control.Outcome(True, 9.0, name="old"))
        kept = control.read_last(state)
        assert kept is not None and kept.name == "new"


@pytest.mark.anyio
async def test_playlist_publication_and_import_upgrades_wait_for_a_pause() -> None:
    from shijhon.music_imports.upgrade import Upgrades
    from shijhon.playlists.service import Playlists

    pause = Pause()
    ran: list[str] = []

    async def publish(*args: object) -> None:
        ran.append("publish")

    async def recover() -> int:
        ran.append("recover")
        return 0

    playlists = Playlists.__new__(Playlists)
    playlists.fence = pause
    playlists._publish_fenced = publish  # type: ignore[method-assign]
    upgrades = Upgrades.__new__(Upgrades)
    upgrades.imports = type("Imports", (), {"fence": pause})()  # type: ignore[assignment]
    upgrades._recover = recover  # type: ignore[method-assign]
    async with anyio.create_task_group() as group, pause.paused(wait=1) as held:
        assert held
        group.start_soon(playlists.publish, None, {}, "x", {})
        group.start_soon(upgrades.recover)
        await anyio.sleep(0.1)
        assert ran == []  # (held back for the moment)
    assert sorted(ran) == ["publish", "recover"]


def test_the_practice_navidrome_ends_with_the_practice() -> None:
    """The tether: its starter gone (its pipe closed), the command is stopped."""
    import subprocess
    import sys
    import time

    tether = subprocess.Popen(
        [sys.executable, "-m", "shijhon.backups.tether", "sleep", "60"],
        stdin=subprocess.PIPE,
        start_new_session=True,
    )
    time.sleep(0.5)
    assert tether.poll() is None
    assert tether.stdin is not None
    tether.stdin.close()  # (as when the practice is killed outright)
    assert tether.wait(timeout=15) != 0


def test_the_job_s_service_follows_the_compose_overlays() -> None:
    repo = Path(__file__).parents[2] / "packaging"
    build = (repo / "compose.build.yaml").read_text()
    imports = (repo / "compose.imports.yaml").read_text()
    existing = (repo / "compose.existing-navidrome.yaml").read_text()
    assert build.count("image: ${COMPOSE_PROJECT_NAME:-shijhon}:local") == 3  # (backup too)
    assert "  backup:" in build and "  backup:" in imports and "  backup:" in existing
    assert imports.count('SHIJHON_MUSIC_IMPORTS__ENABLED: "true"') == 2
    assert "existing-navidrome-data}:/navidrome-data:ro" in existing.split("  backup:")[1]


def test_a_pause_whose_listener_started_again_does_not_count(tmp_path: Path) -> None:
    """The pause is given by one listener; another (Shijhon or its listener started again
    on the same socket) cannot answer its resume: the set's moment does not count."""
    pause = Pause()
    with served(tmp_path, pause) as state:
        sock = control.connect(state)
        with pytest.raises(control.PauseFailed, match="not held to the end"):  # noqa: SIM117
            with sock, control.paused(sock) as held:
                assert held.pause
                # The listener goes, and a new one comes on the same path.
                restarted = Pause()
                control_state = state
                stop = threading.Event()

                def again() -> None:
                    async def main() -> None:
                        async with anyio.create_task_group() as group:
                            group.start_soon(control.Control(control_state, restarted).run)
                            while not stop.is_set():  # noqa: ASYNC110 - a thread's event
                                await anyio.sleep(0.02)
                            group.cancel_scope.cancel()

                    anyio.run(main)

                sock.shutdown(2)  # (the old connection is gone with the old listener)
                thread = threading.Thread(target=again, daemon=True)
                thread.start()
                anyio.run(anyio.sleep, 0.2)
        stop.set()
        thread.join(5)


@pytest.mark.anyio
async def test_the_playlist_import_publisher_and_artist_pictures_wait_for_a_pause() -> None:
    from shijhon.artist_pictures import ArtistPictures
    from shijhon.playlists.imports import Imports

    pause = Pause()
    ran: list[str] = []

    class Publisher:
        def __init__(self, imports: object, actor: object) -> None:
            pass

        async def step(self, *args: object) -> None:
            ran.append("import publish")

    imports = Imports.__new__(Imports)
    imports.service = type("Service", (), {"fence": pause})()  # type: ignore[assignment]
    import shijhon.playlists.import_publish as publishing

    original = publishing.Publisher
    publishing.Publisher = Publisher  # type: ignore[assignment,misc]
    pictures = ArtistPictures.__new__(ArtistPictures)
    pictures.fence = pause

    async def remove_all(*args: object) -> None:
        ran.append("pictures removed")

    pictures._remove_all_fenced = remove_all  # type: ignore[method-assign]
    try:
        async with anyio.create_task_group() as group, pause.paused(wait=1) as held:
            assert held
            group.start_soon(imports.publish, None, {}, "x", {})
            group.start_soon(pictures._remove_all, {}, {})
            await anyio.sleep(0.1)
            assert ran == []
        assert sorted(ran) == ["import publish", "pictures removed"]
    finally:
        publishing.Publisher = original  # type: ignore[misc]


def test_a_set_counts_only_when_the_observer_shows_shijhon_s_database_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from shijhon.backups import navidrome_copy

    p = plan(tmp_path)
    real = navidrome_copy.pin

    def commit_between(path: Path, *, table: str) -> navidrome_copy.Pinned:
        if table == "media_file":  # (between the two pins: a commit to Shijhon's database)
            conn = sqlite3.connect(p.database)
            conn.execute("INSERT INTO saved_settings VALUES ('fill', 'x', '1', 1.0, 'admin')")
            conn.commit()
            conn.close()
        return real(path, table=table)

    monkeypatch.setattr(navidrome_copy, "pin", commit_between)
    with pytest.raises(capture.BackupFailed, match="changed between") as failed:
        capture.make(p)
    assert failed.value.kind == "again"
    # Another file put in its place between the observer and the pin: refused too.
    other = tmp_path / "other.sqlite3"
    shutil.copyfile(p.database, other)

    def replaced(path: Path, *, table: str) -> navidrome_copy.Pinned:
        if table == "placeholders":
            os.replace(other, p.database)
        return real(path, table=table)

    monkeypatch.setattr(navidrome_copy, "pin", replaced)
    with pytest.raises(capture.BackupFailed, match="another file is at its place"):
        capture.make(p)
    assert sets.sets_in(p.folder) == []


def test_without_an_observer_only_a_database_nobody_has_open_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An observer that cannot read: refused, unless the database is idle (no WAL or
    journal) and stays exactly so - Shijhon stopped, read without locks from a read-only
    folder."""
    from shijhon.backups import navidrome_copy

    monkeypatch.setattr(capture, "OBSERVER_TRIES", 0)
    p = plan(tmp_path)
    holder = sqlite3.connect(p.database)  # (open, so its WAL is there: not idle)
    holder.execute("PRAGMA journal_mode = WAL")
    holder.execute("INSERT INTO saved_settings VALUES ('a', 'b', '1', 1.0, 'admin')")
    holder.commit()
    with pytest.raises(capture.BackupFailed, match="could not be watched"):
        capture.make(p)
    holder.close()  # (closed: checkpointed, no WAL left)
    state = p.database.parent
    state.chmod(0o555)  # (read without locks: sidecars cannot be made)
    real = navidrome_copy.pin

    def opened_between(path: Path, *, table: str) -> navidrome_copy.Pinned:
        if table == "media_file":  # (someone opens it for writing between the pins)
            state.chmod(0o755)
            writer = sqlite3.connect(p.database)
            writer.execute("INSERT INTO saved_settings VALUES ('c', 'd', '1', 1.0, 'admin')")
            writer.commit()
            opened_between.writer = writer  # type: ignore[attr-defined]
        return real(path, table=table)

    try:
        made = capture.make(p)  # (idle and unchanged: it counts)
        assert sets.check(made.path)[1] == []
        monkeypatch.setattr(navidrome_copy, "pin", opened_between)
        with pytest.raises(capture.BackupFailed, match=r"opened for writing|changed between"):
            capture.make(p)
    finally:
        state.chmod(0o755)
        if hasattr(opened_between, "writer"):
            opened_between.writer.close()

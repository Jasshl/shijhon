"""The backup job: ``shijhon backup``, run as a process of its own - its own container in
Compose, its own systemd service (and timer) on NixOS - with read access to Shijhon's
state, Navidrome's data and the placeholder folder, and write access to the backups folder
alone. Shijhon's service never reads Navidrome's database or a backup set: it only pauses
its library writes for the set's moment, over its backup channel (``control``), and shows
the outcome the job reports there on the Diagnostics page.

With Shijhon stopped (no answer on the channel), the job holds Shijhon's writer lock for
the moment instead - a Shijhon that starts meanwhile waits for its supervisor's next try.
A Shijhon that runs (its writer lock is held) but does not answer on the channel is a
failure: the job never makes a set without the pause.

A set whose moment did not hold, or whose pieces disagree, is made again (twice at most).
Only a set that is whole and checked counts: it is published, then older automatic sets
beyond ``keep`` go, then the outcome is written to ``status.json`` in the backups folder
and reported to Shijhon. A failure changes neither the schedule's clock nor the sets kept.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import logging
import os
import time
from collections.abc import Iterator
from dataclasses import asdict
from pathlib import Path

from shijhon.backups import capture, control, sets
from shijhon.config import Settings

log = logging.getLogger(__name__)

ATTEMPTS = 3
RETRY_SECONDS = 3600.0  # a failed scheduled backup is tried again after this


def _holder(settings: Settings) -> tuple[capture.Hold, str]:
    """How the set's moment is held: Shijhon's pause, or its writer lock when it is
    stopped."""
    state = settings.state_dir
    try:
        control.connect(state).close()
    except control.Unreachable:
        return _locked(settings), sets.STOPPED

    def pause() -> contextlib.AbstractContextManager[control.Held]:
        return _paused(state)

    return pause, sets.PAUSED


@contextlib.contextmanager
def _paused(state: Path) -> Iterator[control.Held]:
    try:
        sock = control.connect(state)
    except (control.Unreachable, OSError) as exc:
        raise capture.BackupFailed(
            f"Shijhon's backup channel stopped answering ({exc})", "again"
        ) from None
    with sock, control.paused(sock) as held:
        yield held


def _locked(settings: Settings) -> capture.Hold:
    """The moment with Shijhon stopped: its writer lock held, so that none starts. A
    missing lock file is refused (a Shijhon starting meanwhile would make another one and
    not see this one)."""
    database = settings.database_path

    @contextlib.contextmanager
    def hold() -> Iterator[control.Held]:
        target = database.resolve()
        lock = target.with_name(target.name + ".lock")
        try:
            fd = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            raise capture.BackupFailed(
                f"Shijhon is stopped and its lock file {lock} is missing (a state folder"
                " restored from a backup set has none): start Shijhon once, or create the"
                " empty file as Shijhon's user (touch, mode 600), then back up again",
                "refused",
            ) from None
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                    raise capture.BackupFailed(
                        "Shijhon runs, but its backup channel"
                        f" ({settings.state_dir / control.SOCKET}) does not answer: is it the"
                        " same version as this job, and can the job reach that file?"
                    ) from None
                raise
            yield control.Held("stopped")
        finally:
            os.close(fd)

    return hold


def plan_for(
    settings: Settings,
    navidrome_db: Path,
    folder: Path,
    *,
    configuration: Path | None,
    trigger: str,
) -> capture.Plan:
    library = settings.navidrome.library_path
    if library is None:
        raise capture.BackupFailed("navidrome.library_path is not set", "refused")
    hold, state = _holder(settings)
    return capture.Plan(
        database=settings.database_path,
        navidrome_db=navidrome_db,
        library_root=library,
        placeholder_folder=settings.placeholders.folder,
        folder=folder,
        hold=hold,
        state=state,
        configuration=configuration,
        trigger=trigger,
        library_id=settings.navidrome.library_id,
        music_imports=settings.music_imports.folder if settings.music_imports.enabled else "",
    )


def read_status(folder: Path) -> control.Outcome | None:
    try:
        return control.Outcome.of(json.loads((folder / sets.STATUS).read_text()))
    except (OSError, ValueError, TypeError):
        return None


def _write_status(folder: Path, outcome: control.Outcome) -> None:
    with contextlib.suppress(OSError):
        temporary = folder / f".{sets.STATUS}.tmp"
        fd = os.open(temporary, os.O_CREAT | os.O_TRUNC | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(json.dumps(asdict(outcome)))
        os.replace(temporary, folder / sets.STATUS)


def run_once(
    settings: Settings,
    navidrome_db: Path,
    folder: Path,
    *,
    configuration: Path | None = None,
    trigger: str = sets.MANUAL,
    keep: int = 0,
) -> capture.Made:
    """One set, with its retries; then the older automatic sets beyond ``keep``, the
    outcome written and reported - all under the backups folder's lock, so that another
    job's outcome never comes between. A refusal before anything was written (an
    overlapping folder, a missing part, another job) writes nothing. Raises
    :class:`capture.BackupFailed` when no set was made."""
    at = time.time()
    plan = plan_for(settings, navidrome_db, folder, configuration=configuration, trigger=trigger)
    capture.check_inputs(plan)  # (refused before the folder is touched)
    with capture.folder_lock(folder):
        previous = read_status(folder)
        last_ok = previous.last_ok_at if previous is not None else 0.0
        made: capture.Made | None = None
        error = capture.BackupFailed("no attempt was made")
        for attempt in range(ATTEMPTS):
            try:
                if attempt:
                    plan = plan_for(
                        settings, navidrome_db, folder, configuration=configuration,
                        trigger=trigger,
                    )  # fmt: skip
                made = capture.make(plan, now=lambda: at, locked=True)
                break
            except capture.BackupFailed as exc:
                error = exc
                if exc.kind != "again" or attempt == ATTEMPTS - 1:
                    break
                log.info("backup: tried again (%s)", exc)
                time.sleep(2.0 * (attempt + 1))
        if made is None:
            outcome = control.Outcome(False, at, trigger, str(error), last_ok_at=last_ok)
            if error.kind != "refused":
                _write_status(folder, outcome)
                control.report(settings.state_dir, outcome)
            raise error
        manifest = made.manifest
        removed = sets.prune(folder, keep, newest=made.path) if trigger == sets.SCHEDULED else []
        for old in removed:
            log.info("backup: an older automatic backup removed: %s", old.name)
        outcome = control.Outcome(
            True, at, trigger, "", made.path.name, manifest.size, manifest.written,
            made.digest, manifest.seconds, manifest.paused_seconds,
            len(manifest.differences), at,
        )  # fmt: skip
        _write_status(folder, outcome)
        control.report(settings.state_dir, outcome)
    return made


def due(folder: Path, every_hours: float, now: float, retry_at: float) -> float:
    """When the next scheduled set is due: ``every_hours`` after the last one that worked,
    or now when none did; after a failure, not before ``retry_at``."""
    status = read_status(folder)
    base = status.last_ok_at if status is not None and status.last_ok_at else 0.0
    nxt = base + every_hours * 3600 if base else now
    return max(nxt, retry_at)


def run_every(
    settings: Settings,
    navidrome_db: Path,
    folder: Path,
    *,
    every_hours: float,
    keep: int,
    configuration: Path | None = None,
) -> None:
    """The schedule, for as long as the job runs (the Compose service's small scheduler)."""
    retry_at = 0.0
    while True:
        wait = due(folder, every_hours, time.time(), retry_at) - time.time()
        if wait > 0:
            time.sleep(min(wait, 600.0))
            continue
        try:
            made = run_once(
                settings, navidrome_db, folder, configuration=configuration,
                trigger=sets.SCHEDULED, keep=keep,
            )  # fmt: skip
            log.info("backup: %s (%s)", made.path, sets.megabytes(made.manifest.size))
            retry_at = 0.0
        except capture.BackupFailed as exc:
            log.error("backup: no backup was made: %s", exc)
            retry_at = time.time() + RETRY_SECONDS
        except Exception as exc:  # (the schedule goes on; said, tried again later)
            log.exception("backup: no backup was made: %s", type(exc).__name__)
            retry_at = time.time() + RETRY_SECONDS


def said(made: capture.Made) -> list[str]:
    manifest = made.manifest
    counts = manifest.counts
    lines = [
        f"backup written: {made.path}",
        f"  {sets.SHIJHON_DATABASE}: Shijhon's database at schema {manifest.schema},"
        f" {counts.get('releases', 0)} release(s), {counts.get('placeholders', 0)}"
        " placeholder(s)",
        f"  {sets.NAVIDROME_DATABASE}: Navidrome's database, {counts.get('songs', 0)}"
        f" song(s), {counts.get('users', 0)} account(s), {counts.get('favorites', 0)}"
        f" favorite(s), {counts.get('playlists', 0)} playlist(s)",
        f"  {sets.PLACEHOLDERS}/: {len(manifest.placeholders())} file(s) of the placeholder"
        f" folder ({manifest.linked} shared with the set before, checked)",
        f"  {sets.megabytes(manifest.size)} in all, {sets.megabytes(manifest.written)} written"
        f" now; took {manifest.seconds:.1f} s"
        + (
            f", library writes paused {manifest.paused_seconds:.2f} s"
            if manifest.state == sets.PAUSED
            else " (Shijhon was not running)"
        ),
        "  checked: every file against the manifest; Shijhon's records, the placeholder"
        " folder and Navidrome's database agree",
    ]
    lines += [f"  recorded (a start of Shijhon puts it right): {d}" for d in manifest.differences]
    lines += [f"  left out (not a file or a folder): {e}" for e in manifest.left_out]
    if manifest.music_imports:
        lines.append(
            f"  not in it: the music imports folder ({manifest.music_imports}); back it up on"
            " its own"
        )
    lines.append("  not in it: the service account's password file (give it again to restore)")
    lines.append(f"practice a restore with: shijhon practice-restore {made.path}")
    return lines

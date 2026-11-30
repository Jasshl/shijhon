"""Making one backup set (``sets``), by the backup job (``job``) - never by Shijhon's
service, which only pauses its library writes for the set's moment (``control``).

What has to agree: Shijhon's database (which placeholders and releases there are, at which
paths, with which song IDs), the placeholder folder's files, and Navidrome's database (the
songs at those paths, and the favorites, playlists and plays that refer to them). Every
write that changes them together runs inside Shijhon's ``locks.Pause`` - the placeholder
engine's locks, imports' placing and publication, their removal, artist lists' file
writes, the startup repairs. So the set is made like this:

1. The placeholder folder's files are copied while everything runs. A file that has the
   size and modification time of its copy in the newest set before is linked from there
   only when both are read and their checksums agree; on any doubt it is copied again.
   Each copy notes the file's size, modification time, inode and change time as they were
   before it was read.
2. The set's moment (``hold``): Shijhon's writes are paused (or, with Shijhon stopped, its
   writer lock is held, so none starts). Meanwhile both databases are held at this moment
   by read transactions, and the folder is looked at again: each file that is new or no
   longer as it was when copied is copied again, a file that is gone leaves the set. Then
   the writes go on. A pause that was not held to the end does not count: the set is made
   again.
3. Both databases are copied from their read transactions with SQLite's online backup and
   checked with its integrity check.
4. Before the set gets its name it is checked as a restore would check it: every file
   against the manifest, and Shijhon's records, the folder and Navidrome's database
   against each other (``lineup``). Only then does it get its name, in one rename.

Before anything is copied the free space is checked against what the set needs - the
databases and the placeholder files not shared with the set before - and before each copy
again, so a link that cannot be made never eats into the room kept free. A set that fails
or is stopped leaves no folder under a set's name; nothing of the installation is changed:
the backup only reads.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import logging
import os
import shutil
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from pathlib import Path

from shijhon import __version__
from shijhon.backups import lineup, navidrome_copy, sets
from shijhon.backups.control import Held, PauseFailed
from shijhon.backups.sets import Entry, Manifest
from shijhon.placeholders import durable

log = logging.getLogger(__name__)

# Free space a set leaves beyond its own size (the services keep writing).
MARGIN = 256 * 2**20
_FULL = (errno.ENOSPC, errno.EDQUOT)


class BackupFailed(RuntimeError):
    """No set was made; the message says why (paths and sizes, nothing secret).
    ``kind``: ``no_room`` (with ``needed`` and ``free``), ``busy`` (another backup),
    ``again`` (the moment did not hold, or the pieces disagreed: worth another try) or
    ``error``."""

    def __init__(
        self, message: str, kind: str = "error", *, needed: int = 0, free: int = 0
    ) -> None:
        super().__init__(message)
        self.kind, self.needed, self.free = kind, needed, free


# The set's moment: a context manager that holds Shijhon's library writes (or its writer
# lock) for its block, and yields a ``control.Held`` (afterwards: how long the writes were
# held). It raises at its end when the moment was not held to the end.
Hold = Callable[[], AbstractContextManager[Held]]


@dataclass
class Plan:
    database: Path  # Shijhon's
    navidrome_db: Path
    library_root: Path
    placeholder_folder: str
    folder: Path  # where sets go
    hold: Hold
    state: str = sets.PAUSED  # how the moment is held (sets.PAUSED or sets.STOPPED)
    configuration: Path | None = None
    trigger: str = sets.MANUAL
    library_id: int = 1
    music_imports: str = ""  # the imports folder, when imports are on
    # Test hook: called with a step's name ("copied", "held", "databases", "checked",
    # "named"); tests stop or kill the backup there.
    step: Callable[[str], None] | None = None

    @property
    def placeholders(self) -> Path:
        return self.library_root / self.placeholder_folder


@dataclass(frozen=True)
class Made:
    path: Path
    manifest: Manifest
    digest: str  # the manifest's SHA-256


@dataclass(frozen=True)
class Seen:
    size: int
    mtime_ns: int
    ino: int
    ctime_ns: int


def _seen(info: os.stat_result) -> Seen:
    return Seen(info.st_size, info.st_mtime_ns, info.st_ino, info.st_ctime_ns)


def survey(root: Path) -> tuple[dict[str, Seen], list[str]]:
    """The files below ``root`` (relative path -> what they are now), and the entries that
    are neither files nor folders (links and the like: left out, and said)."""
    found: dict[str, Seen] = {}
    other: list[str] = []
    stack = [root]
    while stack:
        here = stack.pop()
        try:
            entries = list(os.scandir(here))
        except FileNotFoundError:  # (a folder removed meanwhile)
            continue
        for entry in entries:
            relative = Path(entry.path).relative_to(root).as_posix()
            if entry.is_symlink():
                other.append(relative)
            elif entry.is_dir(follow_symlinks=False):
                stack.append(Path(entry.path))
            elif entry.is_file(follow_symlinks=False):
                try:
                    found[relative] = _seen(entry.stat(follow_symlinks=False))
                except FileNotFoundError:
                    continue
            else:
                other.append(relative)
    return found, sorted(other)


def disjoint(folder: Path, inputs: dict[str, Path]) -> None:
    """The backups folder neither is, nor is inside, nor holds any of the inputs - by
    their paths, and by the folders' identities (device and inode), so that another name
    for the same folder (a second mount of it) is found too: no folder of an input is the
    backups folder or one of its parents. Checked before anything is written."""
    target = folder.resolve()
    for what, path in inputs.items():
        source = path.resolve()
        if target == source or source in target.parents or target in source.parents:
            raise _overlap(folder, what, path)
    ours = set()
    here = target
    while True:
        with contextlib.suppress(OSError):
            info = here.stat()
            ours.add((info.st_dev, info.st_ino))
        if here.parent == here:
            break
        here = here.parent
    for what, path in inputs.items():
        if what == "the music folder":
            continue  # (all of it is not walked: the placeholder folder is)
        for directory, dirs, _ in os.walk(path):
            with contextlib.suppress(OSError):
                info = os.stat(directory)
                if (info.st_dev, info.st_ino) in ours:
                    raise _overlap(folder, what, path)
            dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(directory, d))]


def _overlap(folder: Path, what: str, path: Path) -> BackupFailed:
    return BackupFailed(
        f"the backups folder {folder} overlaps {what} ({path}): give it a place of its"
        " own, outside Shijhon's state, Navidrome's data and the music folder",
        "refused",
    )


class _Room:
    """Free space in the backups folder, asked before each write."""

    def __init__(self, folder: Path, free: Callable[[Path], int]) -> None:
        self.folder, self.free = folder, free

    def need(self, size: int) -> None:
        available = self.free(self.folder)
        if available < size + MARGIN:
            raise BackupFailed(
                f"not enough free space in {self.folder}: {sets.megabytes(size)} more is"
                f" needed and {sets.megabytes(MARGIN)} to spare, {sets.megabytes(available)}"
                " is free (remove older backups there, or give the backups another place)",
                "no_room",
                needed=size + MARGIN,
                free=available,
            )


@dataclass
class _Files:
    """The placeholder files copied into the set so far."""

    source: Path  # the live placeholder folder
    target: Path  # the set's placeholders folder
    room: _Room
    entries: dict[str, Entry] = field(default_factory=dict)
    seen: dict[str, Seen] = field(default_factory=dict)  # as each was before its copy
    written: int = 0
    linked: int = 0
    other: list[str] = field(default_factory=list)

    def copy(self, relative: str) -> None:
        """The live file into the set (replacing an earlier copy of it)."""
        source, target = self.source / relative, self.target / relative
        try:
            fd_in = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            self.drop(relative)
            return
        try:
            before = _seen(os.fstat(fd_in))
            self.room.need(before.size)
            _dirs(target.parent)
            with contextlib.suppress(FileNotFoundError):
                target.unlink()
            fd_out = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            try:
                sha, size = hashlib.sha256(), 0
                while chunk := os.read(fd_in, sets.CHUNK):
                    sha.update(chunk)
                    view = memoryview(chunk)
                    while view:
                        view = view[os.write(fd_out, view) :]
                    size += len(chunk)
                os.fsync(fd_out)
            finally:
                os.close(fd_out)
        finally:
            os.close(fd_in)
        os.utime(target, ns=(before.mtime_ns, before.mtime_ns))
        name = f"{sets.PLACEHOLDERS}/{relative}"
        self.entries[relative] = Entry(name, size, sha.hexdigest(), before.mtime_ns)
        self.seen[relative] = before
        self.written += size

    def link(self, relative: str, earlier: Path, entry: Entry, now: Seen) -> bool:
        """The copy of the set before, linked in - only when the live file and that copy
        are both read and their checksums are the entry's (False: copy it)."""
        try:
            live = sets.digest(self.source / relative)
            old = sets.digest(earlier)
        except (OSError, sets.SetError):
            return False
        if live != (entry.size, entry.sha256) or old != live:
            return False
        target = self.target / relative
        _dirs(target.parent)
        try:
            os.link(earlier, target, follow_symlinks=False)
        except OSError:
            return False
        self.entries[relative] = replace(entry)
        self.seen[relative] = now
        self.linked += 1
        return True

    def drop(self, relative: str) -> None:
        self.entries.pop(relative, None)
        self.seen.pop(relative, None)
        with contextlib.suppress(FileNotFoundError):
            (self.target / relative).unlink()


def _dirs(folder: Path) -> None:
    """``folder`` and its missing parents, each readable by its owner only."""
    for made in durable.made_dirs(folder):
        made.mkdir(mode=0o700, exist_ok=True)
        made.chmod(0o700)


def precopy(files: _Files, previous: sets.Found | None) -> None:
    """Step 1: every file of the folder into the set, while everything runs."""
    found, files.other = survey(files.source)
    earlier = {e.path: e for e in previous.manifest.placeholders()} if previous else {}
    for relative, now in sorted(found.items()):
        name = f"{sets.PLACEHOLDERS}/{relative}"
        old = earlier.get(name)
        if (
            previous is not None
            and old is not None
            and (old.size, old.mtime_ns) == (now.size, now.mtime_ns)
        ):
            with contextlib.suppress(sets.SetError):
                if files.link(relative, sets.safe_path(previous.path, name), old, now):
                    continue
        files.copy(relative)


def settle(files: _Files) -> int:
    """Step 2, during the moment: the set's files made the folder's as it is now. Returns
    how many files were copied again or taken out."""
    found, files.other = survey(files.source)
    changed = 0
    for relative in [r for r in files.entries if r not in found]:
        files.drop(relative)
        changed += 1
    for relative, now in found.items():
        if files.seen.get(relative) != now:
            files.copy(relative)
            changed += 1
    return changed


@contextlib.contextmanager
def folder_lock(folder: Path) -> Iterator[None]:
    """One backup at a time in a folder: from before its first write until after its
    pruning and its outcome (``busy`` otherwise)."""
    try:
        made = durable.made_dirs(folder)
        for path in made:
            path.mkdir(mode=0o700, exist_ok=True)
            durable.sync_dir(path.parent)
        fd = os.open(folder / sets.LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        raise BackupFailed(f"{folder} cannot be written ({exc.strerror or exc})") from None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                raise BackupFailed(f"another backup is being made in {folder}", "busy") from None
            raise BackupFailed(f"{folder} cannot hold a lock ({exc.strerror})") from None
        yield
    finally:
        os.close(fd)


def _stamp(at: float) -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(at))


def _clear(folder: Path) -> None:
    for entry in folder.iterdir():
        if sets.PARTIAL.match(entry.name) and entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)


def check_inputs(plan: Plan) -> bytes:
    """What must hold before anything is written; the configuration file's contents."""
    for path, what in ((plan.database, "Shijhon's database"),
                       (plan.navidrome_db, "Navidrome's database")):  # fmt: skip
        if not path.is_file():
            raise BackupFailed(f"no {what} at {path}", "refused")
    if not plan.placeholders.is_dir():
        raise BackupFailed(
            f"no placeholder folder at {plan.placeholders} (is the music folder there?)",
            "refused",
        )
    disjoint(
        plan.folder,
        {
            "Shijhon's state folder": plan.database.parent,
            "Navidrome's data folder": plan.navidrome_db.parent,
            "the music folder": plan.library_root,
            "the placeholder folder": plan.placeholders,
        },
    )
    if plan.configuration is None:
        return b""
    try:
        return plan.configuration.read_bytes()
    except OSError as exc:
        raise BackupFailed(
            f"the configuration file {plan.configuration} cannot be read"
            f" ({exc.strerror or type(exc).__name__})",
            "refused",
        ) from None


def make(
    plan: Plan,
    *,
    now: Callable[[], float] = time.time,
    free: Callable[[Path], int] = lambda folder: shutil.disk_usage(folder).free,
    locked: bool = False,
) -> Made:
    """Make a set by ``plan``. Raises :class:`BackupFailed`; nothing of a failed set is
    left under a set's name. One backup at a time per folder (``busy``); ``locked``: the
    caller holds ``folder_lock`` already."""
    started = time.monotonic()
    configuration = check_inputs(plan)
    if locked:
        return _make(plan, configuration, now(), started, _Room(plan.folder, free))
    with folder_lock(plan.folder):
        return _make(plan, configuration, now(), started, _Room(plan.folder, free))


def _make(plan: Plan, configuration: bytes, at: float, started: float, room: _Room) -> Made:
    folder = plan.folder
    try:
        _clear(folder)
    except OSError as exc:
        raise BackupFailed(f"{folder}: {exc.strerror or exc}") from None
    name, taken = f"shijhon-backup-{_stamp(at)}", 1
    while (folder / name).exists() or (folder / f".{name}.partial").exists():
        taken += 1
        name = f"shijhon-backup-{_stamp(at)}-{taken}"
    final, partial = folder / name, folder / f".{name}.partial"
    found = sets.sets_in(folder)
    previous = found[-1] if found else None
    # What it needs, before anything is copied: the databases (as large as they are now)
    # and the files not shared with the set before by their size and time.
    current, _ = survey(plan.placeholders)
    earlier = {e.path: e for e in previous.manifest.placeholders()} if previous else {}
    fresh = sum(
        s.size
        for r, s in current.items()
        if (old := earlier.get(f"{sets.PLACEHOLDERS}/{r}")) is None
        or (old.size, old.mtime_ns) != (s.size, s.mtime_ns)
    )
    databases = sum(_logical(p) for p in (plan.database, plan.navidrome_db))
    room.need(databases + fresh)
    try:
        partial.mkdir(mode=0o700)
    except OSError as exc:
        raise BackupFailed(f"{folder} cannot be written ({exc.strerror or exc})") from None
    pinned: list[navidrome_copy.Pinned] = []
    try:
        files = _Files(plan.placeholders, partial / sets.PLACEHOLDERS, room)
        files.target.mkdir(mode=0o700)
        precopy(files, previous)
        _at(plan, "copied")
        # A catch-up while everything runs, so that the moment has little left to copy;
        # the moment itself still looks at the whole folder again and completes it.
        settle(files)
        with plan.hold() as held:
            _at(plan, "held")
            settle(files)
            # Both databases held, and Shijhon's shown unchanged from before its pin until
            # Navidrome's is in place: both copies are of one moment.
            pinned += _pin_both(plan)
        paused = held.seconds
        shijhon, navidrome = pinned
        for source, target in ((shijhon, sets.SHIJHON_DATABASE),
                               (navidrome, sets.NAVIDROME_DATABASE)):  # fmt: skip
            room.need(source.size)
            navidrome_copy.write_copy(source, partial / target)
            source.close()
        _at(plan, "databases")
        entries = list(files.entries.values())
        for top in (sets.SHIJHON_DATABASE, sets.NAVIDROME_DATABASE):
            size, sha = sets.digest(partial / top)
            entries.append(Entry(top, size, sha))
            files.written += size
        if plan.configuration is not None:
            _write_private(partial / sets.CONFIGURATION, configuration)
            size, sha = sets.digest(partial / sets.CONFIGURATION)
            entries.append(Entry(sets.CONFIGURATION, size, sha))
        manifest = Manifest(
            made_at=at,
            trigger=plan.trigger,
            state=plan.state,
            shijhon_version=__version__,
            schema=shijhon.schema,
            placeholder_folder=plan.placeholder_folder,
            library_id=plan.library_id,
            navidrome_version=_navidrome_schema(partial / sets.NAVIDROME_DATABASE),
            music_imports=plan.music_imports,
            counts=_counts(partial),
            left_out=tuple(files.other),
            paused_seconds=round(paused, 3),
            linked=files.linked,
            written=files.written,
            files=tuple(sorted(entries, key=lambda e: e.path)),
        )
        manifest = _verified(plan, partial, manifest)
        _at(plan, "checked")
        manifest = replace(manifest, seconds=round(time.monotonic() - started, 3))
        _finish(partial, manifest, plan)
        digest = hashlib.sha256((partial / sets.MANIFEST).read_bytes()).hexdigest()
        os.rename(partial, final)  # (final did not exist: under the folder's lock)
        durable.sync_dir(folder)
        _at(plan, "named")
    except BaseException as exc:
        for held_db in pinned:
            held_db.close()
        with contextlib.suppress(OSError):
            shutil.rmtree(partial)
        raise _said(exc) from None
    return Made(final, manifest, digest)


def _said(exc: BaseException) -> BaseException:
    """A failure in the words of :class:`BackupFailed` (others as they are)."""
    if isinstance(exc, BackupFailed):
        return exc
    if isinstance(exc, PauseFailed):
        return BackupFailed(str(exc), "again")
    if isinstance(exc, sqlite3.Error):
        return BackupFailed(
            f"a database is not one this Shijhon can read ({exc}): is it the Navidrome"
            " version Shijhon is tested with, and this Shijhon's schema?"
        )
    cause = exc.__cause__ if isinstance(exc, navidrome_copy.CopyFailed) else exc
    if isinstance(cause, OSError) and cause.errno in _FULL:
        return BackupFailed(f"the disk filled up while the backup was written ({cause})", "no_room")
    if isinstance(exc, navidrome_copy.CopyFailed):
        return BackupFailed(str(exc), "again" if "try again" in str(exc) else "error")
    if isinstance(exc, (OSError, sets.SetError)):
        return BackupFailed(f"the backup could not be written ({exc})")
    return exc


def _verified(plan: Plan, partial: Path, manifest: Manifest) -> Manifest:
    """Step 4: the set checked as a restore checks it, before it gets its name; the
    differences a start puts right recorded."""
    (partial / sets.MANIFEST).write_text(manifest.text())
    try:
        _, wrong = sets.check(partial)
    finally:
        (partial / sets.MANIFEST).unlink()
    if wrong:
        raise BackupFailed("the set differs from what was copied: " + "; ".join(wrong[:5]))
    found = lineup.check(
        partial / sets.SHIJHON_DATABASE,
        partial / sets.NAVIDROME_DATABASE,
        partial / sets.PLACEHOLDERS,
        placeholder_folder=plan.placeholder_folder,
        library_id=plan.library_id,
    )
    if found.problems:
        raise BackupFailed(
            "Shijhon's records, the placeholder folder and Navidrome's database do not agree"
            " in the copies: " + "; ".join(found.problems),
            "again",
        )
    return replace(manifest, differences=tuple(found.differences))


def _at(plan: Plan, step: str) -> None:
    if plan.step is not None:
        plan.step(step)


OBSERVER_TRIES = 5  # an observer that cannot read yet (a lock held a moment) is asked again
_CHANGED = "Shijhon's database changed between the two databases' pins"


def _file(path: Path) -> tuple[int, int, int, int]:
    """A file's device, inode, size and modification time."""
    info = os.stat(path)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _quiet(path: Path) -> bool:
    """Whether nobody has the database open for writing: no WAL and no journal beside it."""
    return not any(os.path.lexists(f"{path}{suffix}") for suffix in ("-wal", "-journal"))


def _pin_both(plan: Plan) -> list[navidrome_copy.Pinned]:
    """Shijhon's database pinned, then Navidrome's - counted as one moment only when
    Shijhon's database is positively shown unchanged from before its pin until after
    Navidrome's: by an observer connection's commit count (SQLite's ``data_version``) on
    the very file pinned (its device and inode, before and after), or - for a database
    nobody has open, read without locks - by its staying so (no WAL or journal appearing,
    the same file, size and time). Anything else fails the attempt ("again")."""
    source = plan.database.resolve()
    before = _file(source)
    observer: sqlite3.Connection | None = None
    version: int | None = None
    for attempt in range(OBSERVER_TRIES):
        try:
            observer = sqlite3.connect(
                f"{source.as_uri()}?mode=ro", uri=True, isolation_level=None, timeout=0.2
            )
            version = int(observer.execute("PRAGMA data_version").fetchone()[0])
            break
        except sqlite3.Error:
            if observer is not None:
                observer.close()
                observer = None
            time.sleep(0.05 * (attempt + 1))
    quiet = observer is None and _quiet(source)
    if observer is None and not quiet:
        raise BackupFailed(
            "Shijhon's database could not be watched between the pins (an observer could"
            " not read it)",
            "again",
        )
    pinned: list[navidrome_copy.Pinned] = []
    try:
        pinned.append(navidrome_copy.pin(source, table="placeholders"))
        pinned.append(navidrome_copy.pin(plan.navidrome_db, table="media_file"))
        after = _file(source)
        same = after[:2] == before[:2] and pinned[0].source == f"{before[0]}:{before[1]}"
        if not same:
            raise BackupFailed(f"{_CHANGED} (another file is at its place)", "again")
        if observer is not None:
            try:
                now = int(observer.execute("PRAGMA data_version").fetchone()[0])
            except sqlite3.Error:
                raise BackupFailed(f"{_CHANGED}: its observer stopped reading", "again") from None
            if now != version:
                raise BackupFailed(_CHANGED, "again")
        elif not _quiet(source) or after != before:
            raise BackupFailed(f"{_CHANGED} (it was opened for writing)", "again")
    except BaseException:
        for held in pinned:
            held.close()
        raise
    finally:
        if observer is not None:
            with contextlib.suppress(sqlite3.Error):
                observer.close()
    return pinned


def _logical(path: Path) -> int:
    """A database's size as SQLite counts it (its pages), whatever its WAL holds; the
    file's size when it cannot be asked."""
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            pages = conn.execute("PRAGMA page_count").fetchone()[0]
            size = conn.execute("PRAGMA page_size").fetchone()[0]
            return int(pages) * int(size)
        finally:
            conn.close()
    except sqlite3.Error:
        with contextlib.suppress(OSError):
            return path.stat().st_size
    return 0


def _navidrome_schema(path: Path) -> str:
    """Navidrome's schema version in its database (its migrations' table), or "unknown"."""
    with contextlib.suppress(sqlite3.Error), contextlib.closing(sets.open_copy(path)) as conn:
        row = conn.execute(
            "SELECT MAX(version_id) FROM goose_db_version WHERE is_applied"
        ).fetchone()
        if row and row[0] is not None:
            return f"schema {int(row[0])}"
    return "unknown"


def _write_private(target: Path, data: bytes) -> None:
    fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
        os.fsync(fd)
    finally:
        os.close(fd)


def _counts(partial: Path) -> dict[str, int]:
    counts: dict[str, int] = {}
    queries = {
        sets.SHIJHON_DATABASE: {
            "releases": "SELECT COUNT(*) FROM releases",
            "placeholders": "SELECT COUNT(*) FROM placeholders",
            "delivered": "SELECT COUNT(*) FROM placeholders WHERE state = 'delivered'",
        },
        sets.NAVIDROME_DATABASE: {
            "songs": "SELECT COUNT(*) FROM media_file",
            "users": "SELECT COUNT(*) FROM user",
            "favorites": "SELECT COUNT(*) FROM annotation WHERE starred",
            "plays": "SELECT COALESCE(SUM(play_count), 0) FROM annotation",
            "playlists": "SELECT COUNT(*) FROM playlist",
            "playlist_entries": "SELECT COUNT(*) FROM playlist_tracks",
        },
    }
    for name, asked in queries.items():
        with contextlib.closing(sets.open_copy(partial / name)) as conn:
            for key, sql in asked.items():
                with contextlib.suppress(sqlite3.Error):
                    counts[key] = int(conn.execute(sql).fetchone()[0])
    return counts


def _finish(partial: Path, manifest: Manifest, plan: Plan) -> None:
    held = [(sets.CONFIGURATION, "Shijhon's configuration file")] if plan.configuration else []
    left_out = [
        "your own music (back it up as you do)",
        "the service account's password file: give it again when you restore",
        "settings given in the environment or an environment file",
        "caches Shijhon fills again by itself (catalog covers, DASH audio, downloads under"
        " way, the collection's query index)",
    ]
    if plan.music_imports:
        left_out.insert(
            1,
            f"the music imports folder ({plan.music_imports} in the music folder): back it"
            " up and restore it on its own (its records are in Shijhon's database)",
        )
    left_out += [f"{entry} (not a file or a folder)" for entry in manifest.left_out]
    _write_private(partial / sets.README, sets.readme(manifest, held, left_out).encode())
    _write_private(partial / sets.MANIFEST, manifest.text().encode())
    for directory, _, _ in os.walk(partial):
        durable.sync_dir(Path(directory))

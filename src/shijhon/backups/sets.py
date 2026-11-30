"""A backup set: one folder that holds what has to agree for an installation to work.

``shijhon-backup-<UTC time>`` holds a copy of Shijhon's database (``shijhon.sqlite3``), a
copy of Navidrome's database (``navidrome.db``: the song IDs, accounts, favorites,
playlists and plays), the placeholder folder's files (``placeholders/``), Shijhon's
configuration file when there is one (``shijhon.toml``; never the service account's
password file: a restore asks for it again), a ``README.txt`` and the manifest
(``manifest.json``).

A set counts only when all three parts are in it and verified: the backup job writes it
under a temporary name, checks every file against the manifest and the pieces against each
other (``lineup``), and only then gives it its name in one rename (``job``). The manifest
says what the set is: the versions and the schema, counts of what the databases hold, the
differences between Shijhon's records and the folder that were recorded rather than
refused, and every file with its size, SHA-256 and modification time.

Paths in a manifest are checked before anything is read or written by them: relative,
without ``..``, and reached without following a link (``safe_path``). A set holds secrets -
the settings saved on the dashboard, Navidrome's accounts - so its folders and files are
readable by their owner only, from their creation.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import time
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path

from shijhon.placeholders import durable
from shijhon.store.db import latest_schema

FORMAT = 2
MANIFEST = "manifest.json"
README = "README.txt"
STATUS = "status.json"
SHIJHON_DATABASE = "shijhon.sqlite3"
NAVIDROME_DATABASE = "navidrome.db"
CONFIGURATION = "shijhon.toml"
PLACEHOLDERS = "placeholders"
LOCK = ".backup.lock"
NAME = re.compile(r"^shijhon-backup-\d{8}T\d{6}Z(-\d+)?$")
# What a stop leaves while a set is written, or while an old one is removed: exactly these
# names, nothing else is touched.
PARTIAL = re.compile(r"^\.shijhon-backup-\d{8}T\d{6}Z(-\d+)?\.(partial|removing)$")
CHUNK = 1024 * 1024
# How the stores were kept in step: Shijhon ran and paused its library writes while the
# set's state was noted, or it did not run (the job held its writer lock).
PAUSED, STOPPED = "paused", "stopped"
MANUAL, SCHEDULED = "manual", "schedule"
TOP_FILES = (SHIJHON_DATABASE, NAVIDROME_DATABASE, CONFIGURATION)


class SetError(RuntimeError):
    """The folder is not a backup set this Shijhon can use; the message says why."""


@dataclass(frozen=True)
class Entry:
    """One file of a set, by its path in the set ("/" between the parts)."""

    path: str
    size: int
    sha256: str
    mtime_ns: int = 0  # of the file it is a copy of (placeholder files get it back)


@dataclass(frozen=True)
class Manifest:
    made_at: float
    trigger: str  # MANUAL or SCHEDULED
    state: str  # PAUSED or STOPPED
    shijhon_version: str
    schema: int
    placeholder_folder: str  # in the library, as configured
    library_id: int = 1
    navidrome_version: str = ""
    music_imports: str = ""  # the imports folder in the library, when imports are on
    counts: dict[str, int] = field(default_factory=dict)
    # Differences between Shijhon's records and the folder that a start puts right (a
    # write a stop left unfinished): recorded, one line each, not refused.
    differences: tuple[str, ...] = ()
    left_out: tuple[str, ...] = ()  # entries of the folder not in the set (links)
    paused_seconds: float = 0.0  # how long library writes were paused
    seconds: float = 0.0  # how long the backup took
    linked: int = 0  # placeholder files shared with the set before (verified)
    written: int = 0  # bytes written for this set (the rest is shared)
    files: tuple[Entry, ...] = ()
    format: int = FORMAT

    @property
    def size(self) -> int:
        return sum(entry.size for entry in self.files)

    def entry(self, path: str) -> Entry | None:
        return next((e for e in self.files if e.path == path), None)

    def placeholders(self) -> list[Entry]:
        prefix = PLACEHOLDERS + "/"
        return [e for e in self.files if e.path.startswith(prefix)]

    def text(self) -> str:
        data = asdict(self)
        data["made"] = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(self.made_at))
        return json.dumps(data, indent=1, sort_keys=True) + "\n"


def valid_relative(path: str) -> bool:
    """A path inside a folder: relative, "/" between its parts, no empty part, ".", ".."
    or backslash, no control characters."""
    if not path or path.startswith("/") or "\\" in path or "\x00" in path:
        return False
    if any(not ch.isprintable() for ch in path):
        return False
    return all(part not in ("", ".", "..") for part in path.split("/"))


def valid_folder(name: str) -> bool:
    """A placeholder folder as the configuration accepts one: relative, inside the
    library (any name: the set's own ``placeholders`` folder is another place)."""
    return valid_relative(name)


def parse(text: str) -> Manifest:
    """The manifest of ``text``; :class:`SetError` when it is not one this version reads,
    or when a path in it would lead outside its set."""
    try:
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("not an object")
        if data.get("format") != FORMAT:
            raise SetError(
                f"the manifest is of format {data.get('format')!r}; this Shijhon reads"
                f" format {FORMAT}"
            )
        data.pop("made", None)
        files = tuple(
            Entry(str(f["path"]), int(f["size"]), str(f["sha256"]), int(f.get("mtime_ns", 0)))
            for f in data.pop("files")
        )
        counts = {str(k): int(v) for k, v in dict(data.pop("counts", {})).items()}
        differences = tuple(str(x) for x in data.pop("differences", ()))
        left_out = tuple(str(x) for x in data.pop("left_out", ()))
        known = set(Manifest.__dataclass_fields__) - {"files", "counts"}
        manifest = Manifest(
            **{k: v for k, v in data.items() if k in known},
            files=files,
            counts=counts,
            differences=differences,
            left_out=left_out,
        )
    except SetError:
        raise
    except (ValueError, KeyError, TypeError) as exc:
        raise SetError(f"the manifest cannot be read ({type(exc).__name__})") from None
    if not valid_folder(manifest.placeholder_folder):
        raise SetError("the manifest names a placeholder folder that is not a folder name")
    for entry in manifest.files:
        if not valid_relative(entry.path) or not (
            entry.path in TOP_FILES or entry.path.startswith(PLACEHOLDERS + "/")
        ):
            raise SetError(f"the manifest names a file outside the set: {entry.path!r}")
        if entry.size < 0 or not re.fullmatch(r"[0-9a-f]{64}", entry.sha256):
            raise SetError(f"the manifest's entry for {entry.path!r} is not valid")
    return manifest


def read_manifest(folder: Path) -> Manifest:
    path = folder / MANIFEST
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        raise SetError(f"{folder} has no {MANIFEST}: it is not a backup set") from None
    except OSError as exc:
        raise SetError(f"{path} cannot be read ({exc.strerror or type(exc).__name__})") from None
    try:
        with os.fdopen(fd, "rb") as stream:
            text = stream.read(64 * 1024 * 1024).decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SetError(f"{path} cannot be read ({type(exc).__name__})") from None
    return parse(text)


def safe_path(root: Path, relative: str) -> Path:
    """``root / relative``, after checking that no part of the way is a link and that the
    path is a valid relative one (``SetError`` otherwise). The last part may be missing."""
    if not valid_relative(relative):
        raise SetError(f"not a path inside the set: {relative!r}")
    here = root
    for part in relative.split("/"):
        here = here / part
        try:
            info = os.lstat(here)
        except FileNotFoundError:
            return root / relative
        if stat.S_ISLNK(info.st_mode):
            raise SetError(f"{relative}: a link on the way (links are never followed)")
    return here


def open_file(root: Path, relative: str) -> int:
    """A file of a set opened for reading, never through a link."""
    path = safe_path(root, relative)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise SetError(f"{relative}: not a file")
    return fd


def digest_fd(fd: int) -> tuple[int, str]:
    sha, size = hashlib.sha256(), 0
    while chunk := os.read(fd, CHUNK):
        sha.update(chunk)
        size += len(chunk)
    return size, sha.hexdigest()


def digest(path: Path) -> tuple[int, str]:
    """A file's size and SHA-256, as read (never through a link)."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        return digest_fd(fd)
    finally:
        os.close(fd)


def files_in(folder: Path) -> Iterator[str]:
    """The entries below ``folder`` that are not folders, by their relative path ("/"
    between the parts); links are named too (never followed)."""
    stack = [folder]
    while stack:
        here = stack.pop()
        with os.scandir(here) as entries:
            for entry in sorted(entries, key=lambda e: e.name):
                if entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
                else:
                    yield Path(entry.path).relative_to(folder).as_posix()


def check(folder: Path, *, databases: bool = True) -> tuple[Manifest, list[str]]:
    """The set in ``folder`` against its manifest: what is wrong with it, one line each
    (none: it is whole). Every file is read. ``databases``: also SQLite's integrity check
    of both databases, and whether this Shijhon can use the schema. :class:`SetError` when
    there is no manifest to check against."""
    manifest = read_manifest(folder)
    wrong: list[str] = []
    listed = {entry.path for entry in manifest.files}
    for entry in manifest.files:
        try:
            fd = open_file(folder, entry.path)
        except FileNotFoundError:
            wrong.append(f"{entry.path}: missing")
            continue
        except (SetError, OSError) as exc:
            wrong.append(f"{entry.path}: {exc}")
            continue
        try:
            size, sha = digest_fd(fd)
        finally:
            os.close(fd)
        if size != entry.size:
            wrong.append(f"{entry.path}: {size} bytes, the manifest says {entry.size}")
        elif sha != entry.sha256:
            wrong.append(f"{entry.path}: its contents differ from the manifest's checksum")
    extra = [p for p in files_in(folder) if p not in listed and p not in (MANIFEST, README)]
    wrong += [f"{path}: not in the manifest" for path in extra]
    for name in (SHIJHON_DATABASE, NAVIDROME_DATABASE):
        if name not in listed:
            wrong.append(f"{name}: the set has no {name} (a set holds all three parts)")
    try:
        if not stat.S_ISDIR(os.lstat(folder / PLACEHOLDERS).st_mode):
            wrong.append(f"{PLACEHOLDERS}/: not a folder")
    except FileNotFoundError:
        wrong.append(f"{PLACEHOLDERS}/: missing (a set holds all three parts)")
    if databases and not wrong:
        wrong += _databases(folder, manifest)
    return manifest, wrong


def _databases(folder: Path, manifest: Manifest) -> list[str]:
    wrong = []
    for name in (SHIJHON_DATABASE, NAVIDROME_DATABASE):
        try:
            with contextlib.closing(open_copy(folder / name)) as conn:
                found = [str(r[0]) for r in conn.execute("PRAGMA integrity_check")]
                schema = int(conn.execute("PRAGMA user_version").fetchone()[0])
        except sqlite3.Error as exc:
            wrong.append(f"{name}: not a database SQLite can read ({exc})")
            continue
        if found != ["ok"]:
            wrong.append(f"{name}: fails SQLite's integrity check ({found[0]})")
        elif name == SHIJHON_DATABASE and schema != manifest.schema:
            wrong.append(f"{name}: at schema {schema}, the manifest says {manifest.schema}")
    if manifest.schema > latest_schema():
        wrong.append(
            f"{SHIJHON_DATABASE}: at schema {manifest.schema}, newer than this Shijhon's"
            f" ({latest_schema()}): use the version the backup was made with"
            f" ({manifest.shijhon_version}) or a later one"
        )
    return wrong


def open_copy(path: Path) -> sqlite3.Connection:
    """A database file nobody writes (a set's copy), read without writing anything beside
    it or into it."""
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


@dataclass(frozen=True)
class Found:
    path: Path
    manifest: Manifest


def sets_in(folder: Path) -> list[Found]:
    """The sets in ``folder`` this version reads, the oldest first (by when they were
    made, then by name). Only their manifests are read: ``check`` reads the rest."""
    try:
        entries = list(folder.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return []
    found = []
    for entry in entries:
        if not NAME.match(entry.name) or entry.is_symlink() or not entry.is_dir():
            continue
        with contextlib.suppress(SetError):
            found.append(Found(entry, read_manifest(entry)))
    return sorted(found, key=lambda f: (f.manifest.made_at, f.path.name))


def prune(folder: Path, keep: int, *, newest: Path) -> list[Path]:
    """Remove the automatic sets in ``folder`` beyond the newest ``keep``, once ``newest``
    (a whole, verified set) is in place. A set made by hand is never removed, and never
    counted. Returns what went."""
    if keep <= 0:
        return []
    automatic = [f for f in sets_in(folder) if f.manifest.trigger == SCHEDULED]
    if not automatic or automatic[-1].path != newest:  # (only after the newest set)
        return []
    gone = []
    for old in automatic[:-keep]:
        # Out of the sets' names first, in one rename: a stop leaves a whole set or a
        # leftover the next backup removes, never half a set under a set's name.
        aside = old.path.with_name(f".{old.path.name}.removing")
        os.rename(old.path, aside)
        shutil.rmtree(aside)
        gone.append(old.path)
    if gone:
        durable.sync_dir(folder)
    return gone


def megabytes(size: int) -> str:
    return f"{size / 2**20:.1f} MB"


def readme(manifest: Manifest, held: list[tuple[str, str]], left_out: list[str]) -> str:
    made = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(manifest.made_at))
    kept = (
        "Shijhon paused its library writes while the state of all three was noted"
        if manifest.state == PAUSED
        else "Shijhon was not running while their state was noted"
    )
    lines = [
        f"A backup set made by Shijhon {manifest.shijhon_version} on {made}.",
        "",
        f"{SHIJHON_DATABASE}: Shijhon's database at schema {manifest.schema}. It holds the"
        " settings saved on the dashboard, secrets included.",
        f"{NAVIDROME_DATABASE}: Navidrome's database (song IDs, accounts, favorites,"
        " playlists, plays). It holds Navidrome's secrets.",
        f"{PLACEHOLDERS}/: the files of the placeholder folder"
        f" ({manifest.placeholder_folder} in the music folder).",
    ]
    lines += [f"{name}: {what}." for name, what in held]
    lines += [
        f"{MANIFEST}: the versions, counts and every file's size and checksum.",
        "",
        f"The three belong together: {kept}. Restore them together, with Shijhon and"
        " Navidrome stopped.",
        "",
        "Not in it:",
    ]
    lines += [f"- {item}" for item in left_out]
    lines += [
        "",
        "Keep it private: it holds secrets. Files that did not change are shared with the"
        " set before (hard links): damage to one is damage to both, so keep copies on"
        " another device too.",
        "",
        "Practice a restore without touching the installation: shijhon practice-restore"
        ' <this folder>. The restore steps are in docs/deployment.md, "Restoring".',
    ]
    return "\n".join(lines) + "\n"

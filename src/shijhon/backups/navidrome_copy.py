"""A database held at one moment, and its copy: Navidrome's or Shijhon's, for a backup set.

Both are read by the backup job (``job``), never by Shijhon's service: the job holds each
database in a read transaction (``export.open_pinned``: read-only, also from a read-only
folder) while Shijhon's library writes are paused, and copies it afterwards with SQLite's
online backup, which reads through that transaction: the copy is the database as of the
moment the transaction began, whatever is written meanwhile. The file read is checked to
be the same one before and after (its device and inode), and the copy with SQLite's
integrity check.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from shijhon.navidrome.export import ExportError, identity, open_pinned


class CopyFailed(RuntimeError):
    """No copy was made; the message says why."""


@dataclass
class Pinned:
    """A database held at one moment, by a read transaction."""

    path: Path
    conn: sqlite3.Connection
    unchanged: Callable[[], bool]  # whether the file read stayed as it was (see open_pinned)
    size: int  # bytes the copy needs
    source: str  # the file read (device:inode)
    schema: int

    def close(self) -> None:
        with contextlib.suppress(sqlite3.Error):
            self.conn.close()


def pin(database: Path, *, table: str) -> Pinned:
    """``database`` in a read transaction (``CopyFailed`` when it cannot be, or when it has
    no ``table``: it is not the database it should be)."""
    if not database.is_file():
        raise CopyFailed(f"no database at {database}")
    try:
        source = identity(database)
        conn, unchanged = open_pinned(database)
    except (ExportError, OSError) as exc:
        raise CopyFailed(str(exc)) from None
    try:
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
        size = conn.execute("PRAGMA page_size").fetchone()[0]
        schema = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", [table]).fetchone():
            raise CopyFailed(f"{database} is not the database expected (no {table} table)")
    except sqlite3.Error as exc:
        conn.close()
        raise CopyFailed(f"{database} cannot be read ({exc})") from None
    except CopyFailed:
        conn.close()
        raise
    return Pinned(database, conn, unchanged, int(pages) * int(size), source, schema)


def write_copy(pinned: Pinned, target: Path) -> None:
    """The pinned state as the new file ``target`` (readable by its owner only from its
    creation; one file, no journal beside it), checked. ``CopyFailed`` - and no file -
    when it cannot be made, when the file read changed or was replaced while it was read,
    or when the copy fails SQLite's integrity check."""
    try:
        os.close(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        made = sqlite3.connect(target, isolation_level=None)
        try:
            pinned.conn.backup(made)
            made.execute("PRAGMA journal_mode = DELETE")
            found = [str(r[0]) for r in made.execute("PRAGMA integrity_check")]
        finally:
            made.close()
        if found != ["ok"]:
            raise CopyFailed(f"the copy of {pinned.path} fails SQLite's integrity check")
        if not pinned.unchanged():
            raise CopyFailed(f"{pinned.path} changed while it was copied: try again")
        if identity(pinned.path) != pinned.source:
            raise CopyFailed(f"{pinned.path} was replaced while it was copied: try again")
        fd = os.open(target, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except BaseException as exc:
        for leftover in (target, target.with_name(target.name + "-journal")):
            with contextlib.suppress(OSError):
                leftover.unlink(missing_ok=True)
        if isinstance(exc, sqlite3.Error):
            raise CopyFailed(f"{pinned.path} could not be copied ({exc})") from None
        if isinstance(exc, OSError):
            raise CopyFailed(
                f"the copy of {pinned.path} could not be written"
                f" ({exc.strerror or type(exc).__name__})"
            ) from exc
        raise

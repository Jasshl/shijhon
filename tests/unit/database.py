"""Fresh databases for unit fixtures that need the current schema."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from functools import cache
from pathlib import Path

from shijhon.store import Store, apply_migrations


@cache
def _empty() -> bytes:
    # Only the empty schema is shared. Each test still uses its own file, connections,
    # transactions and locks. Creation, upgrade and recovery tests use the real paths.
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
        apply_migrations(db)
        return db.serialize()


def seed_database(path: Path) -> None:
    if not path.exists() and hasattr(sqlite3.Connection, "serialize"):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with path.open("xb") as file:
            file.write(_empty())


async def open_store(path: Path) -> Store:
    seed_database(path)
    return await Store.open(path)

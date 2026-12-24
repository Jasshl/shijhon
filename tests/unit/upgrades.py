"""Names and schemas of earlier versions, for upgrade tests."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from typing import Any

from shijhon.store import apply_migrations
from shijhon.store.db import load_migrations

MIGRATIONS = Path(__file__).parents[2] / "src" / "shijhon" / "store" / "migrations"
# The membership profiles of the built-in libraries before schema 52.
_OLD_PREFIX = {"all": "default-", "original": "original-", "shijhon": "shijhon-"}


def old_profile_id(owner: str, selection: str) -> str:
    """The membership profile of a built-in library before schema 52 (``all``,
    ``original``, ``shijhon``)."""
    return _OLD_PREFIX[selection] + hashlib.sha256(owner.encode()).hexdigest()[:32]


def at_schema(version: int, path: Path | str = ":memory:") -> tuple[sqlite3.Connection, list[Any]]:
    """A database at ``version``, and every migration."""
    migrations = load_migrations(MIGRATIONS)
    upto = next(i for i, (number, _, _) in enumerate(migrations) if number > version)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA foreign_keys=ON")
    assert apply_migrations(conn, migrations[:upto]) == version
    return conn, migrations


def before_0053(conn: sqlite3.Connection) -> None:
    """Remove the discovery and taste tables to reproduce schema 52."""
    for event in ("inserted", "started", "ended"):
        conn.execute(f"DROP TRIGGER IF EXISTS playlist_failure_{event}")
    conn.execute("DROP TABLE IF EXISTS playlist_failure_notices")
    conn.execute("DROP INDEX IF EXISTS audio_positions")
    if any(
        row[1] == "discovery_consent"
        for row in conn.execute("PRAGMA table_info(agent_oauth_tokens)")
    ):
        conn.execute("ALTER TABLE agent_oauth_tokens DROP COLUMN discovery_consent")
    conn.execute("DROP INDEX IF EXISTS collection_recent_plays")
    for table in ("taste_excluded_songs", "taste_exclusions", "taste_snoozes", "playlist_kept"):
        conn.execute(f"DROP TABLE IF EXISTS {table}")
    for table in ("taste_agent_changes", "taste_agent_requests", "discovery_cache"):
        conn.execute(f"DROP TABLE IF EXISTS {table}")
    for table in (
        "taste_plays", "taste_now_playing", "taste_skips", "taste_exposures", "taste_ratings",
        "taste_steering", "taste_settings", "taste_profiles", "taste_artists",
        "new_release_follows", "new_release_scores", "taste_removed",
    ):  # fmt: skip
        conn.execute(f"DROP TABLE {table}")
    conn.execute("PRAGMA user_version = 52")


def before_0052(conn: sqlite3.Connection) -> None:
    """Turn a database at schema 52 back into the shape 0052 found (its added columns,
    tables and triggers out; what it dropped back, as schema 51 had it), for upgrade
    tests that rebuild an earlier schema by hand."""
    reference, _ = at_schema(51)
    try:
        dropped = reference.execute(
            "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND (name='collection_imported'"
            " OR name GLOB 'collection_imported_*_revision'"
            " OR name GLOB 'collection_history_*_revision'"
            " OR name GLOB 'collection_carryover_*_revision'"
            " OR name='collection_history_activity')"
            " ORDER BY type='table' DESC"
        ).fetchall()
        changed = reference.execute(
            "SELECT name,sql FROM sqlite_master WHERE type='trigger'"
            " AND (name GLOB 'collection_favorites_*'"
            " OR name='collection_preferences_updated_revision')"
        ).fetchall()
    finally:
        reference.close()
    for (trigger,) in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger' AND (name GLOB 'collection_reasons_*'"
        " OR name GLOB 'collection_originals_reason_*'"
        " OR name GLOB 'collection_membership_hand_*')"
    ).fetchall():
        conn.execute(f'DROP TRIGGER "{trigger}"')
    for name, sql in changed:  # (as schema 51 had them)
        conn.execute(f'DROP TRIGGER "{name}"')
        conn.execute(sql)
    conn.execute("DROP TABLE collection_reasons")
    conn.execute("DROP TABLE collection_artist_stars")
    conn.execute("DROP INDEX collection_favorites_item")
    for table, column in (
        ("collection_preferences", "album_list"),
        ("collection_history", "played_at"),
        ("collection_pending", "played"),
        ("collection_profiles", "earlier"),
    ):
        conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    for (sql,) in dropped:
        conn.execute(sql)

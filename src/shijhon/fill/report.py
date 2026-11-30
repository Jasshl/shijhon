"""``shijhon matches``: the album matches as a text report - the albums that need a look,
the completed albums and the rest, per catalog and region. It reads the database without
changing it (the server may be running). The dashboard's Library page shows the same.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any

_ORDER = ("filled", "deferred", "complete", "review", "none", "failed", "kept")
_NAMES = {
    "filled": "completed with songs added",
    "deferred": "completed, nothing added yet",
    "complete": "complete already",
    "review": "needing a look",
    "none": "not completed",
    "failed": "failed (tried again by itself)",
    "kept": "not completed by an administrator's choice",
}


class ReportError(Exception):
    """The database cannot be read (the message says why)."""


def report(database: Path, *, everything: bool = False) -> str:
    """The report; ``everything`` also lists the completed albums, those not completed and
    the complete ones (otherwise only counted). Raises ``ReportError``."""
    if not database.is_file():
        raise ReportError(f"no database at {database}")
    try:
        conn = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT scope, album_id, outcome, release_ref, reason, candidates, title,"
                " artist, picked,"
                " album_id IN (SELECT owned_album_id FROM releases WHERE owned_album_id IS NOT"
                " NULL) AS has_release FROM album_matches ORDER BY scope, artist, title, album_id"
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise ReportError(f"cannot read {database}: {exc}") from None
    if not rows:
        return "No album has been matched yet."
    lines: list[str] = []
    for scope in dict.fromkeys(row["scope"] for row in rows):
        lines += _scope(scope, [r for r in rows if r["scope"] == scope], everything)
    return "\n".join(lines)


def _scope(scope: str, found: list[sqlite3.Row], everything: bool) -> list[str]:
    # An album with a release is completed with songs added (also under another catalog),
    # whatever its match.
    rows = [{**dict(r), "outcome": "filled"} if r["has_release"] else dict(r) for r in found]
    look = [r for r in rows if r["outcome"] == "review" and not _part(r)]
    lines = [f"{scope}: {len(rows)} album(s) checked", "  " + _counts(rows)]
    sections = [
        ("Needing a look", look),
        ("Failed (tried again by itself)", [r for r in rows if r["outcome"] == "failed"]),
        ("Not completed by an administrator's choice", [r for r in rows if r["outcome"] == "kept"]),
    ]
    if everything:
        sections += [
            ("Completed with songs added", [r for r in rows if r["outcome"] == "filled"]),
            ("Completed, nothing added yet", [r for r in rows if r["outcome"] == "deferred"]),
            ("Parts of another album", [r for r in rows if _part(r)]),
            ("Complete already", [r for r in rows if r["outcome"] == "complete"]),
            ("Not completed", [r for r in rows if r["outcome"] == "none"]),
        ]
    for heading, entries in sections:
        if entries:
            lines += ["", f"{heading}:"]
            lines += [f"  {_line(r)}" for r in entries]
    lines.append("")
    return lines


def _part(row: Any) -> bool:
    return row["outcome"] == "review" and str(row["reason"] or "").startswith("part of ")


def _counts(rows: list[Any]) -> str:
    counts = Counter(r["outcome"] for r in rows)
    return ", ".join(f"{_NAMES[o]} {counts[o]}" for o in _ORDER if counts[o])


def _album(row: Any) -> str:
    if row["title"]:
        return f"{row['artist'] or '?'} - {row['title']}"
    return f"album {row['album_id']}"


def _line(row: Any) -> str:
    album = _album(row)
    outcome = row["outcome"]
    picked = " (picked among several)" if row["picked"] else ""
    if outcome in ("filled", "deferred") and row["release_ref"]:
        return f"{album}: from {row['release_ref']}{picked}"
    text = f"{album}: {row['reason'] or outcome}"
    candidates = [c for c in str(row["candidates"] or "").split(",") if c]
    if outcome in ("review", "kept", "none") and candidates:
        text += f" [candidates: {', '.join(candidates)}]"
    return text + picked

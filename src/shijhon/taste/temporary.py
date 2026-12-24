"""Temporary song hides and the state needed to reverse a personal reaction."""

from __future__ import annotations

import json
from typing import Any

import aiosqlite

from shijhon.store import Store
from shijhon.taste import library
from shijhon.taste.changes import Target


async def deadlines(store: Store, owner: str, now: float) -> dict[str, float]:
    """Get each hidden song's deadline, including other IDs for the same recording.
    Only refreshes touch the database. Playback uses the resulting in-memory set.
    """
    rows = await store.fetchall(
        "SELECT item_id,expires_at FROM taste_snoozes WHERE owner_id=? AND expires_at>?",
        [owner, now],
    )
    until = {str(r[0]): float(r[1]) for r in rows}
    pairs = (await library.song_links(store.fetchall, until)).items()
    for catalog, native in pairs:
        until[native] = max(until.get(native, 0), until.get(catalog, 0))
    for catalog, native in pairs:
        until[catalog] = until[native]
    return until


async def previous(
    db: aiosqlite.Connection, owner: str, target: Target | None, entry: aiosqlite.Row | None
) -> str:
    """Save just the displaced choice. Its original row keeps its consumption date.
    If an agent made it, restoring it must also restore that agent's Undo controls.
    """
    agents = []
    if target:
        rows = await db.execute_fetchall(
            "SELECT id,agent_id,agent_name,action,name,note,created_at,original,choice"
            " FROM taste_agent_changes WHERE owner_id=? AND target=? AND kind=? AND item_id=?",
            [owner, *target],
        )
        agents = [list(r) for r in rows]
    return json.dumps(
        {
            "id": entry["id"] if entry else None,
            "item": entry["item_id"] if entry else None,
            "track": entry["track"] if entry else None,
            "agents": agents,
        }
    )


async def restore(db: aiosqlite.Connection, owner: str, entry: aiosqlite.Row) -> None:
    """Restore the choice this still-current reaction replaced, never a later one."""
    saved: dict[str, Any] = json.loads(entry["previous"])
    if saved["id"] is not None:
        await db.execute(
            "UPDATE taste_steering SET undone_at=NULL, undone_by=NULL, track=?"
            " WHERE owner_id=? AND kind=? AND item_id=? AND id=?",
            [saved["track"], owner, entry["kind"], saved["item"], saved["id"]],
        )
    if saved["agents"]:
        control = "hide" if entry["action"] == "hide" else "level"
        await db.executemany(
            "INSERT INTO taste_agent_changes"
            " (owner_id,target,kind,item_id,id,agent_id,agent_name,action,name,note,created_at,"
            " original,choice) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (owner, control, entry["kind"], entry["item_id"], *agent)
                for agent in saved["agents"]
            ],
        )
    await db.execute("UPDATE taste_steering SET previous=NULL WHERE id=?", [entry["id"]])

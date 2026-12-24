"""Reversible agent steering. One transaction covers the grant check, all of the
choices, their Undo records and the request receipt. A person's own decision retires
the agent history for that control alone, even if they choose the same value again.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import aiosqlite

from shijhon.matching.normalize import fold
from shijhon.taste.tuning import AGENT_BATCH_SIZE, AGENT_CHANGES_PER_DAY, DAY

# A target is one control. Hiding an artist and changing how often the artist is
# suggested are two separate decisions, as is following their new releases.
Target = tuple[str, str, str]  # control, kind, ID
FOLLOW_MODES = {"always_follow": "always", "stop_following": "never", "automatic": "auto"}
LEVELS = {"boost": "boost", "less": "turn_off", "clear": ""}
MAX_ID = 300


class SteeringError(ValueError):
    """A steering change that cannot be made."""


@dataclass(frozen=True)
class Change:
    target: Target
    action: str
    name: str
    note: str


def _change(data: dict[str, str]) -> Change:
    action = data.get("action", "")
    kind = data.get("kind", "")
    item, name, note = (data.get(key, "").strip() for key in ("item_id", "name", "note"))
    if kind == "genre":
        item = fold(item)
    if not item or max(len(item), len(name), len(note)) > MAX_ID:
        raise SteeringError("Choose a valid item and keep names and notes to 300 characters.")
    if action in FOLLOW_MODES and kind == "artist":
        control = "follow"
    elif action in LEVELS and kind in ("artist", "genre"):
        control = "level"
    elif action in ("hide", "unhide") and kind in ("song", "album", "artist"):
        control = "hide"
    else:
        raise SteeringError("Choose an action that applies to this item.")
    return Change((control, kind, item), action, name, note)


async def personal(db: aiosqlite.Connection, owner: str, target: Target) -> None:
    await db.execute(
        "DELETE FROM taste_agent_changes WHERE owner_id=? AND target=? AND kind=? AND item_id=?",
        (owner, *target),
    )


async def follow(
    db: aiosqlite.Connection,
    owner: str,
    artist: str,
    name: str,
    mode: str,
    source: str,
    now: float,
) -> None:
    """Apply a follow choice, including the saved releases it affects."""
    if mode == "auto":
        await db.execute(
            "DELETE FROM new_release_follows WHERE owner_id=? AND artist_id=?", [owner, artist]
        )
    else:
        await db.execute(
            "INSERT INTO new_release_follows (owner_id, artist_id, name, mode, source, set_at)"
            " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (owner_id, artist_id) DO UPDATE SET"
            " name=excluded.name, mode=excluded.mode, source=excluded.source,"
            " set_at=excluded.set_at",
            [owner, artist, name[:MAX_ID], mode, source, now],
        )
    if mode == "never":
        for table in ("new_releases", "new_release_artists"):
            await db.execute(
                f"DELETE FROM {table} WHERE owner_id=? AND artist_id=?",  # noqa: S608
                [owner, artist],
            )
        await db.execute(
            "DELETE FROM new_release_scores WHERE owner_id=? AND ref NOT IN"
            " (SELECT ref FROM new_releases WHERE owner_id=?)",
            [owner, owner],
        )
    else:
        # Returning to Automatic may also restore a stopped artist.
        await db.execute(
            "UPDATE new_release_accounts SET next_at=MIN(next_at, ?) WHERE owner_id=?", [now, owner]
        )


async def _current(db: aiosqlite.Connection, owner: str, target: Target) -> dict[str, Any]:
    """The personal baseline or the most recent agent's decision."""
    control, kind, item = target
    if control == "ratings":
        cursor = await db.execute(
            "SELECT rating_steering AS value, source FROM taste_settings WHERE owner_id=?", [owner]
        )
        row = await cursor.fetchone()
        return dict(row) if row else {"value": 1, "source": "dashboard"}
    if control == "follow":
        cursor = await db.execute(
            "SELECT mode AS value, name, source FROM new_release_follows WHERE owner_id=?"
            " AND artist_id=?",
            [owner, item],
        )
        row = await cursor.fetchone()
        return dict(row) if row else {"value": "auto", "source": "dashboard", "name": ""}
    cursor = await db.execute(
        "SELECT id, action AS value FROM taste_steering WHERE owner_id=? AND kind=?"
        " AND item_id=? AND undone_at IS NULL AND action IN (?, ?)",
        [owner, kind, item, *_actions(control)],
    )
    row = await cursor.fetchone()
    return dict(row) if row else {"value": ""}


def _actions(control: str) -> tuple[str, str]:
    return ("hide", "hide") if control == "hide" else ("boost", "turn_off")


def _choice(change: Change) -> dict[str, Any]:
    control = change.target[0]
    if control == "ratings":
        return {"value": int(change.action == "ratings_on"), "source": "agent"}
    if control == "follow":
        return {"value": FOLLOW_MODES[change.action], "source": "agent", "name": change.name}
    return {"value": LEVELS.get(change.action, "hide" if change.action == "hide" else "")}


async def _apply(
    db: aiosqlite.Connection,
    owner: str,
    target: Target,
    choice: dict[str, Any],
    now: float,
    *,
    agent: str = "",
    name: str = "",
    note: str = "",
) -> None:
    """Install a new choice, or restore an existing one when undoing."""
    control, kind, item = target
    value = choice["value"]
    if control == "follow":
        await follow(db, owner, item, choice["name"], value, choice["source"], now)
    elif control == "ratings":
        await db.execute(
            "INSERT INTO taste_settings (owner_id, rating_steering, source, changed_at)"
            " VALUES (?, ?, ?, ?) ON CONFLICT (owner_id) DO UPDATE SET"
            " rating_steering=excluded.rating_steering, source=excluded.source,"
            " changed_at=excluded.changed_at",
            [owner, value, choice["source"], now],
        )
    else:
        await db.execute(
            "UPDATE taste_steering SET undone_at=?, undone_by=? WHERE owner_id=? AND kind=?"
            " AND item_id=? AND undone_at IS NULL AND action IN (?, ?)",
            [now, "agent" if agent else "dashboard", owner, kind, item, *_actions(control)],
        )
        if not value:
            return
        if agent:
            cursor = await db.execute(
                "INSERT INTO taste_steering"
                " (owner_id, action, kind, item_id, name, source, created_at, agent_id, note)"
                " VALUES (?, ?, ?, ?, ?, 'agent', ?, ?, ?)",
                [owner, value, kind, item, name, now, agent, note],
            )
            choice["id"] = cursor.lastrowid
        else:
            await db.execute(
                "UPDATE taste_steering SET undone_at=NULL, undone_by=NULL"
                " WHERE owner_id=? AND id=?",
                [owner, choice["id"]],
            )


async def _record(
    db: aiosqlite.Connection,
    owner: str,
    agent: str,
    agent_name: str,
    change: Change,
    now: float,
) -> int | None:
    current = await _current(db, owner, change.target)
    choice = _choice(change)
    if current["value"] == choice["value"]:
        return None
    cursor = await db.execute(
        "SELECT original FROM taste_agent_changes WHERE owner_id=? AND target=?"
        " AND kind=? AND item_id=? LIMIT 1",
        (owner, *change.target),
    )
    prior = await cursor.fetchone()
    original = prior[0] if prior else json.dumps(current)
    await _apply(
        db,
        owner,
        change.target,
        choice,
        now,
        agent=agent,
        name=change.name,
        note=change.note,
    )
    # The latest choice per grant is enough. An ID is never reused, so an old Undo
    # form cannot take back a newer decision.
    cursor = await db.execute(
        "INSERT OR REPLACE INTO taste_agent_changes (owner_id, agent_id, agent_name, target,"
        " kind, item_id, action, name, note, created_at, original, choice)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            owner,
            agent,
            agent_name,
            *change.target,
            change.action,
            change.name,
            change.note,
            now,
            original,
            json.dumps(choice),
        ),
    )
    return cursor.lastrowid


async def batch(
    db: aiosqlite.Connection,
    owner: str,
    agent: str,
    library: str,
    changes: Sequence[dict[str, str]],
    rating: bool | None,
    key: str,
    dry: bool,
    now: float,
    *,
    input_hash: str = "",
) -> tuple[dict[str, Any], bool]:
    """Return the result and whether the release list needs refreshing."""
    if (not key.strip() and not dry) or len(key) > 300:
        raise SteeringError("Supply a request key of at most 300 characters.")
    if len(changes) > AGENT_BATCH_SIZE or (not changes and rating is None):
        raise SteeringError(f"Send up to {AGENT_BATCH_SIZE} changes or a rating switch.")
    parsed = [_change(data) for data in changes]
    if rating is not None:
        parsed.append(
            Change(("ratings", "settings", ""), "ratings_on" if rating else "ratings_off", "", "")
        )
    if len({c.target for c in parsed}) != len(parsed):
        raise SteeringError("Send one choice per control in each request.")
    cursor = await db.execute(
        "SELECT name, scopes FROM playlist_agent_tokens WHERE id=? AND owner=? AND revoked=0"
        " AND library=? AND NOT EXISTS (SELECT 1 FROM taste_removed WHERE owner_id=?)",
        [agent, owner, library, owner],
    )
    grant = await cursor.fetchone()
    if grant is None or "steer" not in json.loads(grant["scopes"]):
        raise SteeringError("Reconnect and grant Steer suggestions.")
    # A name may resolve to a different ID as the library grows. Replay a matching
    # original request even when its resolution changed while waiting to write.
    digest = (
        input_hash
        or hashlib.sha256(json.dumps([changes, rating], sort_keys=True).encode()).hexdigest()
    )
    if not dry:
        cursor = await db.execute(
            "SELECT input_hash, reply FROM taste_agent_requests WHERE owner_id=?"
            " AND agent_id=? AND request_key=?",
            [owner, agent, key],
        )
        receipt = await cursor.fetchone()
        if receipt is not None:
            if digest != receipt["input_hash"]:
                raise SteeringError("This request key was already used for different choices.")
            return json.loads(receipt["reply"]), False
    cursor = await db.execute(
        "SELECT COALESCE(SUM(changes), 0) FROM taste_agent_requests WHERE owner_id=?"
        " AND agent_id=? AND created_at>=?",
        [owner, agent, now - now % DAY],
    )
    used = await cursor.fetchone()
    assert used is not None
    remaining = AGENT_CHANGES_PER_DAY - int(used[0])
    if len(parsed) > remaining:
        raise SteeringError(f"Only {remaining} agent changes are left today.")
    results = []
    follows = False
    rating_id = None
    for change in parsed:
        if dry:
            existing = await _current(db, owner, change.target)
            changed = existing["value"] != _choice(change)["value"]
            undo_id = None
        else:
            undo_id = await _record(db, owner, agent, str(grant["name"]), change, now)
            changed = undo_id is not None
        if change.target[0] == "ratings":
            rating_id = undo_id
            continue
        follows |= change.target[0] == "follow" and changed
        results.append(
            {
                "action": change.action,
                "kind": change.target[1],
                "item_id": change.target[2],
                "result": "unchanged" if not changed else "would_change" if dry else "changed",
                "undo_id": undo_id,
            }
        )
    reply = {
        "changes": results,
        "rating_steering": rating,
        "rating_undo_id": rating_id,
        "dry_run": dry,
        "remaining": remaining if dry else remaining - len(parsed),
    }
    if not dry:
        await db.execute(
            "INSERT INTO taste_agent_requests"
            " (owner_id, agent_id, request_key, input_hash, created_at, changes, reply)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            [owner, agent, key, digest, now, len(parsed), json.dumps(reply)],
        )
    return reply, follows and not dry


async def undo(
    db: aiosqlite.Connection, owner: str, agent: str, undo_id: int | None, now: float
) -> tuple[int, bool]:
    cursor = await db.execute(
        "SELECT id, target, kind, item_id, original FROM taste_agent_changes"
        " WHERE owner_id=? AND agent_id=? AND (? IS NULL OR id=?)",
        [owner, agent, undo_id, undo_id],
    )
    rows = list(await cursor.fetchall())
    follows = False
    for row in rows:
        target = (row["target"], row["kind"], row["item_id"])
        await db.execute("DELETE FROM taste_agent_changes WHERE id=?", [row["id"]])
        cursor = await db.execute(
            "SELECT id, choice FROM taste_agent_changes WHERE owner_id=? AND target=?"
            " AND kind=? AND item_id=? ORDER BY id DESC LIMIT 1",
            (owner, *target),
        )
        latest = await cursor.fetchone()
        if latest and latest["id"] > row["id"]:
            continue  # Another agent made a later decision.
        choice = json.loads(latest["choice"] if latest else row["original"])
        await _apply(db, owner, target, choice, now)
        follows |= target[0] == "follow"
    return len(rows), follows

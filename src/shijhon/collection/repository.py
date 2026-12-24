# ruff: noqa: S608 -- SQL fragments are fixed choices; all user values are bound.
"""SQL-backed bounded browsing and immutable bulk selection snapshots."""

from __future__ import annotations

import json
import time
from dataclasses import asdict
from typing import Any

from shijhon.collection.contracts import Query
from shijhon.collection.policy import (
    LIBRARY,
    LINK_GLOB,
    chosen_albums_sql,
    favorites_sql,
    kept_albums_sql,
    library_profile_id,
    own_sql,
)
from shijhon.store import Store
from shijhon.views.ids import CatalogId

# Every statement that reads the rules starts with ``WITH_KEYS``: the owner, the library,
# the owner's Your library profile and the profile browsed or changed, bound once, which
# the rules' subqueries read (so each subquery is read once per statement, and repeating a
# rule repeats no parameter).
KEY_COUNT = 4  # the parameters of ``WITH_KEYS``
_KEYS = {
    "owner": "(SELECT owner_id FROM k)",
    "library": "(SELECT library_id FROM k)",
    "profile": "(SELECT own_id FROM k)",
    "selected": "(SELECT profile_id FROM k)",
}
_OWNER, _LIBRARY = _KEYS["owner"], _KEYS["library"]


def _keyed(sql: str) -> str:
    for name, expression in _KEYS.items():
        sql = sql.replace("@" + name, expression)
    return sql


# The albums Your library holds as albums, and the songs it holds as songs (favorites)
# (``policy.levels``).
WITH_KEYS = (
    "WITH k AS (SELECT ? AS owner_id,? AS library_id,? AS own_id,? AS profile_id),"
    " kept AS MATERIALIZED (" + _keyed(kept_albums_sql()) + ") "
)
IN_KEPT = "t.album_id IN kept"
IN_FAVORITE = "t.song_id IN (" + _keyed(favorites_sql("song")) + ")"
# The albums added by hand to the profile browsed or changed (a custom library).
IN_CHOSEN = "t.album_id IN (" + _keyed(chosen_albums_sql(profile="@selected")) + ")"
# The songs in the owner's history (a set read once per statement).
IN_HISTORY = (
    "t.track_key IN (SELECT h.track_key FROM collection_history h"
    f" WHERE h.owner_id={_OWNER} AND h.library_id={_LIBRARY})"
)
# The songs the owner played since a time (one parameter).
IN_PLAYED = (
    "t.track_key IN (SELECT h.track_key FROM collection_history h"
    f" WHERE h.owner_id={_OWNER} AND h.library_id={_LIBRARY} AND h.played_at>=?)"
)
# How long "Recently played" looks back.
RECENT_SECONDS = 90 * 86400.0
# When the owner last played a song (0: never, as far as Shijhon knows).
_LAST_PLAYED = (
    "COALESCE((SELECT h.played_at FROM collection_history h WHERE h.owner_id=p.owner_id"
    " AND h.library_id=t.library_id AND h.track_key=t.track_key),0)"
)


def _favorite(kind: str, column: str) -> str:
    return (
        "EXISTS(SELECT 1 FROM collection_favorites f WHERE f.owner_id=p.owner_id"
        f" AND f.library_id=t.library_id AND f.kind='{kind}' AND f.item_id=t.{column})"
    )


# "Most played and liked first" (the dashboard sort ``liked``), from what Shijhon knows: a
# group's songs played (Shijhon keeps each song's last play, not a count) and its
# favorites. A favorite song weighs as much as LIKED_SONG songs played, the group's album
# or artist favorited as much as LIKED_ALBUM or LIKED_ARTIST songs played. Ties go to the
# latest play, then to the usual artist order.
LIKED_SONG = 2
LIKED_ALBUM = 4
LIKED_ARTIST = 2
LIKED_SQL = (
    f"sum(({_LAST_PLAYED})>0)+{LIKED_SONG}*sum({_favorite('song', 'song_id')})"
    f"+{LIKED_ALBUM}*max({_favorite('album', 'album_id')})"
    f"+{LIKED_ARTIST}*max({_favorite('artist', 'artist_id')})"
)
# Overall counts and sort keys are not attributes of a listed group.
_PAGE_COLUMNS = (
    "group_total",
    "liked",
    "last_played",
    "all_count",
    "saved_count",
    "imported_count",
    "scope_artist",
    "scope_album",
)
_ALPHABETICAL = "artist COLLATE NOCASE,title COLLATE NOCASE,item_key"


def order_sql(query: Query) -> tuple[str, str]:
    """The extra columns a listing's order reads, and its ORDER BY. "Recently played" lists
    the last played first, whatever the sort."""
    if query.view == "played":
        return f",max({_LAST_PLAYED}) AS last_played", "last_played DESC," + _ALPHABETICAL
    if query.sort == "liked":
        return (
            f",{LIKED_SQL} AS liked,max({_LAST_PLAYED}) AS last_played",
            "liked DESC,last_played DESC," + _ALPHABETICAL,
        )
    if query.sort == "title":
        return "", "title COLLATE NOCASE,item_key"
    return "", _ALPHABETICAL


JOIN = (
    " FROM collection_tracks t JOIN collection_profiles p ON "
    "p.owner_id=? AND p.id=? AND p.archived=0"
    " JOIN collection_library_policy lp ON lp.library_id=t.library_id"
    " LEFT JOIN collection_originals o ON o.owner_id=p.owner_id"
    " AND o.library_id=t.library_id AND o.track_key=t.track_key"
    " LEFT JOIN collection_membership m ON m.owner_id=p.owner_id AND m.profile_id=p.id"
    " AND m.library_id=t.library_id AND m.track_key=t.track_key"
)
KEYS = {"song": "track_key", "album": "album_id", "artist": "artist_id"}
# The owner's own import (personal credit, or a song its import was linked to): the old
# "Your imports"/"Shared imports" source filters of recorded changes.
OWN_SQL = (
    "((t.original=1 AND o.owner_id IS NOT NULL)"
    f" OR coalesce(o.provenance_id,'') GLOB '{LINK_GLOB}')"
)
# Source "Imported": an imported file, or a song the owner's import was linked to. Every
# other song is "From the catalog".
IMPORTED_SQL = f"(t.original=1 OR coalesce(o.provenance_id,'') GLOB '{LINK_GLOB}')"
BASE_SQL = own_sql("t", "o")
# Your library (browsed: ``m`` is its hand choice): its rule, then the hand choice.
LIBRARY_SQL = f"COALESCE(m.saved,{IN_KEPT} OR {IN_FAVORITE})"
# A custom library: its hand choices, and the whole albums of the songs added to it.
CUSTOM_SQL = f"COALESCE(m.saved,{IN_CHOSEN})"
# Your library whichever library is browsed: its own hand choice, then its rule.
IN_YOUR_LIBRARY = (
    "COALESCE((SELECT y.saved FROM collection_membership y WHERE y.owner_id=p.owner_id"
    f" AND y.profile_id={_KEYS['profile']} AND y.library_id=t.library_id"
    f" AND y.track_key=t.track_key),{IN_KEPT} OR {IN_FAVORITE})"
)


def keys(owner: str, library: str, profile_id: str) -> list[Any]:
    """The parameters of ``WITH_KEYS``."""
    return [owner, library, library_profile_id(owner), profile_id]


def joined(owner: str, profile_id: str, library: str) -> list[Any]:
    """The parameters of ``WITH_KEYS`` and ``JOIN``, in this order."""
    return [*keys(owner, library, profile_id), owner, profile_id]


def selection_of(owner: str, profile_id: str, selection: str = "") -> str:
    """``library`` for Your library's profile, '' for a custom one."""
    return LIBRARY if selection == LIBRARY or profile_id == library_profile_id(owner) else ""


def rule_sql(selection: str) -> str:
    return LIBRARY_SQL if selection == LIBRARY else CUSTOM_SQL


RESTORABLE_SQL = (
    "(t.present=0 AND t.original=0 AND EXISTS(SELECT 1 FROM collection_history h"
    " JOIN collection_track_aliases a ON a.library_id=h.library_id AND a.track_key=h.track_key"
    " WHERE h.owner_id=p.owner_id AND h.library_id=t.library_id AND h.track_key=t.track_key"
    " AND h.catalog_data<>'{}' AND a.alias='catalog:' ||"
    " json_extract(h.catalog_data,'$.ref.catalog') || ':' ||"
    " json_extract(h.catalog_data,'$.ref.id')))"
)


def pool_sql(query: Query) -> str:
    if query.pool == "server":
        return "t.present=1"
    # The music the account collected: its imports (every original while they are shared),
    # what Your library holds by its rule, what the browsed library holds by hand, and
    # every song in its history (what it played, rated, put into playlists...) - also
    # after it left a library.
    return (
        f"({BASE_SQL} OR (t.present=1 AND ({IN_KEPT} OR {IN_FAVORITE} OR {IN_CHOSEN}"
        f" OR COALESCE(m.saved,0)=1)) OR {IN_HISTORY})"
    )


def saved_sql(selection: str = "") -> str:
    return f"(t.present=1 AND ({rule_sql(selection)}))"


def scope_sql(field: str, value: str) -> tuple[str, list[Any]]:
    """Keep a metadata-only drilldown valid after verified native preparation."""
    catalog = CatalogId.parse(value)
    if field == "album_id" and catalog is not None and catalog.kind == "al":
        return "(t.album_id=? OR t.release_key=?)", [value, str(catalog.ref)]
    if field == "artist_id":
        history = (
            "EXISTS(SELECT 1 FROM collection_history h WHERE h.owner_id=p.owner_id"
            " AND h.library_id=t.library_id AND h.track_key=t.track_key AND "
        )
        if value.startswith("name:"):
            return (
                "(t.artist_id=? OR " + history + "json_extract(h.catalog_data,'$.artist')=?))",
                [value, value[5:]],
            )
        if catalog is not None and catalog.kind == "ar":
            return (
                "(t.artist_id=? OR "
                + history
                + "json_extract(h.catalog_data,'$.artist_refs[0].catalog')=?"
                " AND json_extract(h.catalog_data,'$.artist_refs[0].id')=?))",
                [value, catalog.ref.catalog, catalog.ref.id],
            )
    # The caller selects identifiers only from these fixed structural fields.
    assert field in ("album_id", "artist_id")
    return f"t.{field}=?", [value]


def where(
    library: str, query: Query, selection: str = "", *, now: float | None = None
) -> tuple[str, list[Any]]:
    filters, params = _filters(query, selection, now)
    return "t.library_id=? AND " + pool_sql(query) + filters, [library, *params]


def _filters(query: Query, selection: str, now: float | None = None) -> tuple[str, list[Any]]:
    """Restrictions within the pool, shared by listings and frozen changes."""
    sql = ""
    params: list[Any] = []
    effective = saved_sql(selection)
    if query.view == "saved":
        sql += f" AND ({effective})=1"
    elif query.view == "unsaved":
        sql += f" AND ({effective})=0"
    elif query.view == "played":
        # Catalog music the account played lately that its Your library does not hold
        # (also while a custom library is browsed).
        sql += (
            f" AND t.present=1 AND t.original=0 AND NOT {IMPORTED_SQL} AND {IN_PLAYED}"
            f" AND NOT {IN_YOUR_LIBRARY}"
        )
        params.append((time.time() if now is None else now) - RECENT_SECONDS)
    elif query.view == "original":
        # Recorded changes keep the physical-source meaning of their old filter values.
        sql += " AND t.original=1"
    if query.origin == "imported":
        sql += " AND " + IMPORTED_SQL
    elif query.origin == "catalog":
        sql += " AND NOT " + IMPORTED_SQL
    elif query.origin == "original":
        sql += " AND t.original=1"
    elif query.origin == "own":
        sql += " AND " + OWN_SQL
    elif query.origin == "shared":
        sql += " AND t.original=1 AND NOT " + OWN_SQL
    if query.search.strip():
        sql += " AND instr(t.search_text,?)>0"
        params.append(query.search.strip().casefold())
    for field in ("album_id", "artist_id"):
        if value := getattr(query, field):
            scoped, values = scope_sql(field, value)
            sql += " AND " + scoped
            params.extend(values)
    return sql, params


class Repository:
    def __init__(self, store: Store) -> None:
        self.store = store

    async def browse(
        self, owner: str, library: str, query: Query, profile_id: str, selection_id: str = ""
    ) -> dict[str, Any]:
        selection = selection_of(owner, profile_id, selection_id)
        filters, params = _filters(query, selection)
        key = KEYS[query.scope]
        title = {"song": "title", "album": "album", "artist": "artist"}[query.scope]
        sorting, ordering = order_sql(query)
        scope_columns = scope_totals = ""
        if query.scope == "song" and (query.album_id or query.artist_id):
            field = "album_id" if query.album_id else "artist_id"
            scoped, values = scope_sql(field, query.album_id or query.artist_id)
            scope_columns = f",({scoped}) AS scoped,t.album,t.artist"
            scope_totals = (
                ",min(album) FILTER (WHERE scoped) AS scope_album,"
                "min(artist) FILTER (WHERE scoped) AS scope_artist"
            )
            params.extend(values)

        # Evaluate the library rules once for the page. Keep only the row ID
        # and the facts needed for counts, never a copy of every song's metadata.
        # The pool determines totals and whole-group badges. Only matching songs
        # determine the group's visible fields, sort order and cover.
        pool = (
            ", pool AS MATERIALIZED ("
            f"SELECT t.rowid AS rid,t.{key} AS item_key,{IMPORTED_SQL} AS imported,"
            f"{saved_sql(selection)} AS saved,{RESTORABLE_SQL} AS restorable,"
            f"(1{filters}) AS matches"
            + scope_columns
            + JOIN
            + " WHERE t.library_id=? AND "
            + pool_sql(query)
            + ")"
        )
        groups = (
            ", grouped AS MATERIALIZED ("
            f"SELECT b.item_key,min(t.{title}) AS title,min(t.artist) AS artist,"
            "min(t.album) AS album,min(t.album_id) AS album_id,min(t.artist_id) AS artist_id,"
            "count(*) AS tracks,sum(t.original) AS originals,"
            "sum(t.present) AS available_tracks,sum(t.present=0) AS unavailable_tracks,"
            "sum(b.restorable) AS restorable_tracks,sum(b.imported) AS imported_tracks,"
            "1 AS editable,sum(b.saved) AS saved,sum(t.duration) AS duration,"
            "max(t.indexed_at) AS newest"
            + sorting
            + " FROM pool b JOIN collection_tracks t ON t.rowid=b.rid CROSS JOIN k p"
            " WHERE b.matches GROUP BY b.item_key),"
            f" page AS MATERIALIZED (SELECT * FROM grouped ORDER BY {ordering} LIMIT ? OFFSET ?)"
        )
        details = (
            ", whole AS (SELECT b.item_key,"
            "max(CASE WHEN b.matches THEN json_extract(t.metadata,'$.coverArt') END) AS cover_art,"
            "count(*) AS all_tracks,"
            "sum(b.imported) AS all_imported,sum(b.saved) AS full_saved,"
            "sum(b.restorable) AS full_restorable"
            " FROM pool b JOIN collection_tracks t ON t.rowid=b.rid"
            " WHERE b.item_key IN (SELECT item_key FROM page) GROUP BY b.item_key)"
        )
        # The left join preserves totals even for an empty page or a stale offset.
        totals = (
            ", totals AS (SELECT count(*) AS all_count,coalesce(sum(saved),0) AS saved_count,"
            "coalesce(sum(imported),0) AS imported_count,"
            "(SELECT count(*) FROM grouped) AS group_total" + scope_totals + " FROM pool)"
        )
        join = joined(owner, profile_id, library)
        async with self.store.snapshot() as conn:
            cursor = await conn.execute(
                WITH_KEYS
                + pool
                + groups
                + details
                + totals
                + " SELECT * FROM totals LEFT JOIN page ON 1 LEFT JOIN whole USING(item_key)"
                f" ORDER BY {ordering}",
                [*join[:KEY_COUNT], *params, *join[KEY_COUNT:], library, query.limit, query.offset],
            )
            rows = list(await cursor.fetchall())
            counts = rows[0]
            total = int(counts["group_total"])
            shown = [
                {k: v for k, v in dict(row).items() if k not in _PAGE_COLUMNS}
                for row in rows
                if row["item_key"] is not None
            ]
            scope_label = (
                {"album": counts["scope_album"], "artist": counts["scope_artist"]}
                if scope_columns
                else {}
            )
            cursor = await conn.execute(
                "SELECT mode='legacy_shared' AS legacy_shared"
                " FROM collection_library_policy WHERE library_id=?",
                [library],
            )
            library_policy = await cursor.fetchone()
        return {
            "rows": shown,
            "total": total,
            "counts": {
                "all_count": counts["all_count"],
                "saved_count": counts["saved_count"],
                "unsaved_count": counts["all_count"] - counts["saved_count"],
            },
            "sources": {
                "imported_count": counts["imported_count"],
                "catalog_count": counts["all_count"] - counts["imported_count"],
            },
            "query": asdict(query),
            "scope_label": scope_label,
            "legacy_shared": bool(library_policy and library_policy["legacy_shared"]),
        }

    async def operation(self, owner: str, ident: str) -> dict[str, Any] | None:
        row = await self.store.fetchone(
            "SELECT * FROM collection_operations WHERE owner_id=? AND id=?", [owner, ident]
        )
        return dict(row) if row else None

    async def freeze(self, op: dict[str, Any]) -> None:
        query = Query(**json.loads(op["query"]))
        selected = json.loads(op["selected"])
        selection = selection_of(op["owner_id"], op["profile_id"], str(op.get("selection") or ""))
        condition, params = where(op["library_id"], query, selection)
        join = joined(op["owner_id"], op["profile_id"], op["library_id"])
        key = KEYS[query.scope]
        chosen = ""
        if selected is not None:
            chosen = f" AND t.{key} IN (SELECT value FROM json_each(?))"
            params.append(json.dumps(selected))
        async with self.store.transaction() as conn:
            cursor = await conn.execute(
                "SELECT state FROM collection_operations WHERE id=?", [op["id"]]
            )
            current = await cursor.fetchone()
            if not current or current["state"] != "preparing":
                return
            await conn.execute(
                "DELETE FROM collection_operation_items WHERE operation_id=?", [op["id"]]
            )
            await conn.execute(
                WITH_KEYS
                + "INSERT INTO collection_operation_items(operation_id,track_key,before_saved,"
                "before_revision) SELECT ?,t.track_key,m.saved,COALESCE(m.revision,0)"
                + JOIN
                + " WHERE "
                + condition
                + chosen,
                [*join[:KEY_COUNT], op["id"], *join[KEY_COUNT:], *params],
            )
            cursor = await conn.execute(
                WITH_KEYS
                + f"SELECT count(*) AS n,COALESCE(sum(({saved_sql(selection)})<>?),0) AS affected,"
                f"count(DISTINCT t.{key}) AS group_count"
                + JOIN
                + " JOIN collection_operation_items i ON i.track_key=t.track_key"
                " WHERE t.library_id=? AND i.operation_id=?",
                [
                    *join[:KEY_COUNT],
                    int(op["action"] == "save"),
                    *join[KEY_COUNT:],
                    op["library_id"],
                    op["id"],
                ],
            )
            count = await cursor.fetchone()
            assert count
            affected = count["affected"]
            if op["action"] == "save":
                # A song added by hand brings its album: the album's songs without a choice
                # there come in too.
                cursor = await conn.execute(
                    WITH_KEYS + "SELECT count(*) AS n" + JOIN + " WHERE t.library_id=?"
                    " AND t.present=1 AND m.saved IS NULL AND NOT EXISTS (SELECT 1"
                    " FROM collection_operation_items x WHERE x.operation_id=?"
                    " AND x.track_key=t.track_key) AND t.album_id IN (SELECT r.album_id"
                    " FROM collection_operation_items i JOIN collection_tracks r"
                    " ON r.library_id=t.library_id AND r.track_key=i.track_key"
                    f" WHERE i.operation_id=?) AND NOT ({saved_sql(selection)})",
                    [*join, op["library_id"], op["id"], op["id"]],
                )
                more = await cursor.fetchone()
                affected += more["n"] if more else 0
            await conn.execute(
                "UPDATE collection_operations SET "
                "state='review',total=?,affected=?,group_count=? WHERE id=?",
                [count["n"], affected, count["group_count"], op["id"]],
            )

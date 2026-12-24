"""Look up a song in the listener's own play records and published discovery mixes."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime, timedelta
from sqlite3 import Row
from typing import Any
from urllib.parse import urlencode

import anyio

from shijhon.matching.normalize import fold
from shijhon.playlists.editions import edition_tracks
from shijhon.playlists.service import Playlists

PAGE = 40

# Keep actual plays, the library's last play and imported listens distinguishable.
# The same report can update both the per-play log and the library's timestamp.
_PLAYS = """
SELECT p.played_at AS at, 'play' AS source, p.rowid AS seq,
       t.song_id AS id, t.artist, t.title, t.album,
       '' AS mix, '' AS name, '' AS run, NULL AS songs, NULL AS ids
FROM taste_plays p JOIN collection_tracks t
  ON t.library_id=:library AND t.song_id=p.song_id AND t.present=1
WHERE p.owner_id=:owner AND p.played_at>=:start AND p.played_at<:end
UNION ALL
SELECT h.played_at, 'last', h.rowid, CASE WHEN t.present THEN t.song_id ELSE '' END,
       t.artist, t.title, t.album, '', '', '', NULL, NULL
FROM collection_history h JOIN collection_tracks t
  ON t.library_id=h.library_id AND t.track_key=h.track_key
WHERE h.owner_id=:owner AND h.library_id=:library AND h.played_at>0
  AND h.played_at>=:start AND h.played_at<:end
  AND NOT EXISTS (SELECT 1 FROM taste_plays p WHERE p.owner_id=h.owner_id
                  AND p.played_at BETWEEN h.played_at-1 AND h.played_at+1
                  AND p.song_id=t.song_id)
UNION ALL
SELECT at, 'import', rowid, '', artist, title, album, '', '', '', NULL, NULL
FROM playlist_listens WHERE owner=:owner AND at>=:start AND at<:end
"""

# One row per edition. Expand only complete editions, in publication order, using
# the very same recording IDs as the edition page. No drafts or request playlists.
_MIXES = """
SELECT COALESCE(json_extract(r.data,'$.published_at'),r.created) AS at,
       'mix' AS source, r.rowid AS seq, '' AS id, '' AS artist, '' AS title, '' AS album,
       m.id AS mix, json_extract(m.definition,'$.name') AS name, r.id AS run,
       json_extract(r.data,'$.selected') AS songs, json_extract(r.data,'$.native_ids') AS ids
FROM playlist_mixes m JOIN playlist_runs r ON r.mix=m.id
WHERE m.owner=:owner AND m.playlist_id<>'' AND r.state='published'
  AND json_extract(m.definition,'$.mode')='discovery' AND at>=:start AND at<:end
"""


def boundary(day: str, minutes: str, *, through: bool = False) -> float:
    """The browser sends the UTC offset at each midnight, including after a DST change."""
    if not day:
        return 253402300800 if through else 0
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day):
        raise ValueError
    moment = datetime.fromisoformat(day) + timedelta(days=int(through))
    if minutes:
        if not re.fullmatch(r"-?[0-9]{1,3}", minutes) or abs(int(minutes)) > 840:
            raise ValueError
        return moment.replace(tzinfo=UTC).timestamp() + 60 * int(minutes)
    return moment.timestamp()  # Without JavaScript, the dashboard shows server time.


def _matches(rows: list[Row], words: list[str]) -> Iterator[dict[str, Any]]:
    for row in rows:
        tracks = (
            [t.model_dump() for t in edition_tracks(dict(row))]
            if row["source"] == "mix"
            else [dict(row)]
        )
        for track in tracks:
            if not track["title"] or not track["artist"]:
                continue
            if words:
                fields = [track["title"], track["artist"], track["album"], row["name"]]
                text = " ".join(fold(field) or field.casefold() for field in fields)
                if not all(word in text for word in words):
                    continue
            yield dict(
                track=track,
                source=row["source"],
                at=row["at"],
                mix=row["mix"],
                name=row["name"],
                run=row["run"],
            )


async def find(
    service: Playlists, owner: str, source: str, query: str, start: float, end: float, offset: int
) -> list[dict[str, Any]]:
    """Read in chunks away from the writer. Stop at the first match on the next page."""
    sql = {"plays": _PLAYS, "mixes": _MIXES, "all": _PLAYS + " UNION ALL " + _MIXES}[source]
    params = dict(owner=owner, library=service.requests.library, start=start, end=end)
    words = [fold(w) or w.casefold() for w in query.split()]
    found: list[dict[str, Any]] = []

    def collect(rows: list[Row]) -> None:
        nonlocal offset
        for match in _matches(rows, words):
            if offset:
                offset -= 1
            else:
                found.append(match)
                if len(found) > PAGE:
                    break

    async with (
        service.repo.store.snapshot() as db,
        db.execute(sql + " ORDER BY at DESC,source,seq DESC", params) as cursor,
    ):
        while len(found) <= PAGE and (rows := await cursor.fetchmany(128)):
            await anyio.to_thread.run_sync(collect, list(rows))
    return found


async def results(
    service: Playlists | None, owner: str, params: Mapping[str, str]
) -> dict[str, Any]:
    source = params.get("source", "all")
    if source not in ("all", "plays", "mixes"):
        source = "all"
    query = " ".join(params.get("q", "").split())[:200]
    value = params.get("offset", "")
    offset = int(value) if value.isdecimal() and len(value) <= 8 else 0
    filters = {k: params.get(k, "")[:16] for k in ("since", "through", "start_zone", "end_zone")}
    filters.update(q=query, source=source)
    rows = []
    error = ""
    try:
        start = boundary(filters["since"], filters["start_zone"])
        end = boundary(filters["through"], filters["end_zone"], through=True)
        if start >= end:
            raise ValueError
    except (ValueError, OverflowError, OSError):
        error = "Choose a valid date range with the earlier date first."
    else:
        if service:
            rows = await find(service, owner, source, query, start, end, offset)
        else:
            error = "Shijhon is starting. Try again shortly."

    def page(first: int) -> str:
        return "?" + urlencode({k: v for k, v in filters.items() if v} | {"offset": first})

    return dict(
        filters=filters,
        matches=rows[:PAGE],
        error=error,
        newer=page(max(0, offset - PAGE)) if offset and not error else "",
        older=page(offset + PAGE) if len(rows) > PAGE else "",
    )

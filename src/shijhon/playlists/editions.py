"""Published discovery mixes. A kept copy is an independent native playlist.

A restore enters the normal publisher with a frozen selection and no generation.
A copy has no mix or refresh schedule. Its single creation intent stays with its
source run, so retrying after an interrupted request can only check the same copy.
"""

from __future__ import annotations

import json
import secrets
import time
from typing import TYPE_CHECKING, Any

from pydantic import TypeAdapter, ValidationError

from shijhon.locks import fenced
from shijhon.playlists.model import (
    Connection,
    Definition,
    NativeId,
    PlaylistError,
    SignInRefused,
    Track,
    fingerprint,
)
from shijhon.playlists.resolve import same_recording

if TYPE_CHECKING:
    from shijhon.playlists.service import Playlists

PAGE = 10
_IDS = TypeAdapter(list[NativeId])
_TRACKS = TypeAdapter(list[Track])
_UNAVAILABLE = "This edition is unavailable for this account."


def _songs(row: dict[str, Any]) -> tuple[list[Track], list[str]]:
    """One exact native ID for each song in publication order, including repeats."""
    try:
        tracks = _TRACKS.validate_json(row["songs"] or "[]")
        ids = _IDS.validate_json(row["ids"] or "[]")
    except ValidationError:
        raise PlaylistError("This edition has an incomplete recording list.") from None
    if not tracks or len(ids) != len(tracks) or len(ids) > 100:
        raise PlaylistError("Only complete, nonempty editions can be kept or restored.")
    return tracks, ids


def edition_tracks(row: dict[str, Any]) -> list[Track]:
    """Only pair saved songs with native IDs from the same complete publication."""
    try:
        tracks, ids = _songs(row)
    except PlaylistError:
        return []
    return [
        track.model_copy(update={"id": native}) for track, native in zip(tracks, ids, strict=True)
    ]


async def history(
    service: Playlists, mix: dict[str, Any], offset: int = 0, *, current_only: bool = False
) -> list[dict[str, Any]]:
    """Bound the read independently of previews, skipped weeks and failed runs."""
    if (
        not mix["playlist_id"]
        or Definition.model_validate_json(mix["definition"]).mode != "discovery"
    ):
        return []
    rows = await service.repo.store.fetchall(
        "SELECT r.id,r.mix, COALESCE(json_extract(r.data,'$.published_at'),r.created) AS published,"
        " json_extract(r.data,'$.selected') AS songs, json_extract(r.data,'$.native_ids') AS ids,"
        " k.name AS kept, k.verified FROM playlist_runs r JOIN playlist_mixes m ON m.id=r.mix"
        " LEFT JOIN playlist_kept k ON k.run=r.id"
        " WHERE r.mix=? AND m.owner=? AND r.state='published'"
        " ORDER BY r.created DESC,r.id DESC LIMIT ? OFFSET ?",
        [mix["id"], mix["owner"], 1 if current_only else PAGE + 1, offset],
    )
    editions: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["tracks"] = edition_tracks(item)
        editions.append(item)
    return editions


async def _edition(
    service: Playlists, owner: str, mix: str, run: str
) -> tuple[dict[str, Any], dict[str, Any], list[Track], list[str]]:
    saved = await service.repo.mix(mix, owner)
    if (
        not saved["playlist_id"]
        or Definition.model_validate_json(saved["definition"]).mode != "discovery"
    ):
        raise PlaylistError(_UNAVAILABLE)
    row = await service.repo.store.fetchone(
        "SELECT COALESCE(json_extract(data,'$.published_at'),created) AS published,"
        " json_extract(data,'$.definition.name') AS name,"
        " json_extract(data,'$.selected') AS songs, json_extract(data,'$.native_ids') AS ids"
        " FROM playlist_runs WHERE id=? AND mix=? AND state='published'",
        [run, mix],
    )
    if not row:
        raise PlaylistError(_UNAVAILABLE)
    return saved, dict(row), *_songs(dict(row))


async def keep(service: Playlists, connection: Connection, mix: str, run: str) -> str:
    """Keep the published edition, never a later list of songs or edits from an app."""
    async with service.changing(), fenced(service.fence):
        saved, source, tracks, ids = await _edition(service, connection.user_id, mix, run)
        store = service.repo.store
        existing = await store.fetchone("SELECT * FROM playlist_kept WHERE run=?", [run])
        if existing and existing["verified"]:
            return str(existing["name"])
        if not connection.same_settings(await service.repo.connection(connection.user_id)):
            raise PlaylistError("The connection changed. Reload the mix.")
        await service.client.validate(connection)
        for track, ident in zip(tracks, ids, strict=True):
            native = await service.native_track(connection, ident, library_bound=False)
            if not same_recording(track.model_dump(), native):
                raise PlaylistError("A recording in this edition has changed. Check the mix again.")
        if existing:
            name, provisional, target = (
                existing["name"],
                existing["provisional"],
                existing["playlist_id"],
            )
            if not target:
                listing = await service.client.call(connection, "getPlaylists")
                matches = [
                    p
                    for p in listing.get("playlists", {}).get("playlist", [])
                    if p.get("name") == provisional and p.get("owner") == connection.username
                ]
                if len(matches) != 1:
                    raise PlaylistError(
                        "Could not verify the copy. Check again later. No second copy was made."
                    )
                target = matches[0].get("id")
        else:
            day = time.strftime("%Y-%m-%d %H:%M", time.localtime(source["published"]))
            name = f"{source['name'] or 'Discovery mix'} · {day}"
            provisional = f"Shijhon preparing {secrets.token_hex(16)}"
            # Keep the intent on any ambiguous reply, including cancellation.
            await store.execute(
                "INSERT INTO playlist_kept(run,name,provisional) VALUES(?,?,?)",
                [run, name, provisional],
            )
            try:
                result = await service.client.call(
                    connection,
                    "createPlaylist",
                    [("name", provisional), *(("songId", i) for i in ids)],
                )
            except SignInRefused:
                # The create was rejected before it could write. A refusal during
                # any later check or rename must keep the original intent.
                await store.execute(
                    "DELETE FROM playlist_kept WHERE run=? AND provisional=?"
                    " AND playlist_id='' AND verified=0",
                    [run, provisional],
                )
                raise
            playlist = result.get("playlist")
            target = playlist.get("id") if isinstance(playlist, dict) else None
        if not isinstance(target, str) or not target or target == saved["playlist_id"]:
            raise PlaylistError(
                "The separate playlist could not be verified. Check the copy again."
            )
        await store.execute("UPDATE playlist_kept SET playlist_id=? WHERE run=?", [target, run])
        copy = await service.client.playlist(connection, target)
        _check_copy(copy, target, ids)
        if copy.get("name") == provisional:
            await service.client.call(
                connection, "updatePlaylist", [("playlistId", target), ("name", name)]
            )
            copy = await service.client.playlist(connection, target)
            _check_copy(copy, target, ids)
        if copy.get("name") != name:
            raise PlaylistError("The copy was renamed in a music app. Its name has been kept.")
        principal = await service.client.principal(connection) if service.published else None
        async with store.transaction() as db:
            if service.published and principal:
                await service.published(principal, tracks, ids, db)
            await db.execute("UPDATE playlist_kept SET verified=1 WHERE run=?", [run])
        return str(name)


def _check_copy(copy: dict[str, Any], target: str, ids: list[str]) -> None:
    if (
        copy.get("id") != target
        or copy.get("songCount", len(ids)) != len(ids)
        or [s.get("id") for s in copy.get("entry", [])] != ids
    ):
        raise PlaylistError(
            "The copy's songs could not be verified. Check the playlist in your music app."
        )


async def verify_restore(
    service: Playlists, mix: dict[str, Any], data: dict[str, Any], selected: list[Track]
) -> None:
    """The source edition, not today's length or artist limits, decides what fits."""
    _, _, tracks, ids = await _edition(service, mix["owner"], mix["id"], data["restored_from"])
    if (
        selected != tracks
        or data.get("native_ids") != ids
        or data.get("baseline") != mix["published"]
        or data.get("agent")
    ):
        raise PlaylistError("This selection no longer matches the edition you chose.")


async def restore(
    service: Playlists, connection: Connection, mix: str, run: str, expected: str
) -> str:
    """Replace only the unedited publication shown to this owner on the review page."""
    async with service.changing():
        saved, _, tracks, ids = await _edition(service, connection.user_id, mix, run)
        latest = (await service.repo.runs(mix))[0]
        if (
            latest["data"].get("restored_from") == run
            and latest["data"].get("replaces_run") == expected
        ):
            return str(latest["id"])
        current = await history(service, saved, current_only=True)
        if not current or expected != current[0]["id"] or run == expected:
            raise PlaylistError("The live edition changed. Review it again before restoring.")
        if not connection.same_settings(await service.repo.connection(connection.user_id)):
            raise PlaylistError("The connection changed. Reload the mix.")
        baseline = await service.client.playlist(connection, saved["playlist_id"])
        if (
            baseline.get("id") != saved["playlist_id"]
            or fingerprint(baseline) != saved["published"]
        ):
            raise PlaylistError(
                "The playlist changed in a music app. Your edits are safe. "
                "You can keep a separate copy of this edition."
            )
        if [song["id"] for song in baseline.get("entry", [])] == ids:
            return expected
        ident = secrets.token_hex(12)
        data = {
            "actor": "",
            "definition": json.loads(saved["definition"]),
            "original_name": baseline["name"],
            "selected": [s.model_dump() for s in tracks],
            "native_ids": ids,
            "restored_from": run,
            "replaces_run": expected,
            "baseline": saved["published"],
        }
        async with service.repo.store.transaction() as db:
            active = await db.execute(
                "SELECT 1 FROM playlist_runs WHERE mix=? AND state IN"
                " ('queued','generating','preview','publishing','uncertain')",
                [mix],
            )
            if await active.fetchone():
                raise PlaylistError(
                    "Finish or discard the current run before restoring an edition."
                )
            await db.execute(
                "INSERT INTO playlist_runs(id,mix,created,state,data) VALUES(?,?,?,'publishing',?)",
                [ident, mix, max(time.time(), latest["created"] + 1e-6), json.dumps(data)],
            )
        service.notify()
        return ident

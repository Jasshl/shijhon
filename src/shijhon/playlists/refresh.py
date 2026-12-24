"""When a selection is ready to publish, and the optional new-release playlist."""

from __future__ import annotations

import json
import secrets
import time
from collections import Counter
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from shijhon.catalog.base import CatalogError
from shijhon.catalog.model import CatalogRelease, CatalogTrack
from shijhon.matching.normalize import fold
from shijhon.new_releases import released
from shijhon.playlists.discovery_cache import DiscoveryCache, key
from shijhon.playlists.model import Connection, Definition, PlaylistError, Track
from shijhon.playlists.presets import REPEAT_WINDOW, bounded
from shijhon.playlists.resolve import genre_names, recording_isrcs, searched
from shijhon.taste.steering import Settings
from shijhon.taste.tuning import (
    MAX_ALBUM_READS,
    RELEASE_DAYS,
    RELEASE_LIMIT,
    RELEASE_MIN_SCORE,
    RELEASES_PER_ARTIST,
)
from shijhon.views.ids import album_id

if TYPE_CHECKING:
    from shijhon.playlists.edits import Edits
    from shijhon.playlists.service import Playlists


def empty_reason(data: dict[str, Any], rules: Definition, settings: Settings) -> str:
    """Explain a genuinely empty personal pool, never a failed lookup or an edit."""
    if (
        data.get("eligible_count") != 0
        or data.get("history_complete") is False
        or data.get("selected")
        or data.get("skipped")
        or data.get("target_count")
        or data.get("agent")
        or not bounded(rules)
    ):
        return ""
    if settings.stop_learning:
        return (
            "This mix needs your listening history. Clear “Stop learning from listening” "
            "in Discovery settings to use it."
        )
    if rules.preset == "on_repeat":
        return f"No songs from the last {REPEAT_WINDOW} days of listening fit this mix."
    if rules.preset == "rediscover":
        return f"Rediscover needs songs you last played at least {rules.exclude_days} days ago."
    return "No unheard songs found from albums or artists you enjoy."


def loosened(rules: Definition, excluded: dict[str, int]) -> tuple[str, Definition] | None:
    """One change the listener can make. Never relax a hide or a genre exclusion."""
    if rules.mode != "discovery" or rules.new_from_artists:
        return None
    fields = ("max_per_artist", "repeat_days", "exclude_days")
    for field in sorted(fields, key=lambda key: -excluded.get(key, 0)):
        if not excluded.get(field):
            continue
        if field == "max_per_artist":
            if rules.max_per_artist == 10:
                continue
            limit = rules.max_per_artist + 1
            return (
                f"Allow {limit} songs per artist",
                rules.model_copy(update={"max_per_artist": limit}),
            )
        days = getattr(rules, field)
        if days:
            shorter = days // 2
            label = "Repeat this mix's songs" if field == "repeat_days" else "Include played songs"
            label += f" after {shorter} days" if shorter else " again"
            return label, rules.model_copy(update={field: shorter})
    return None


def completion(data: dict[str, Any], rules: Definition, settings: Settings) -> bool:
    """Keep the original target even when some songs drop out during preparation."""
    if (
        rules.new_from_artists
        or rules.mode == "import"
        or (data.get("agent") or {}).get("kind") == "edit"
    ):
        return False
    if rules.mode == "tracks":
        percent = 100 if rules.require_all else settings.agent_percent
    elif rules.mode == "prompt":
        percent = settings.prompt_percent
    else:
        percent = settings.mix_percent
    target = max(rules.count, int(data.get("target_count", 0)))
    if bounded(rules) and not data.get("target_count"):
        # A preset can only draw from the person's eligible songs. Keep this count
        # fixed across lookup failures and songs dropped during publication.
        eligible = int(data.get("eligible_count", target))
        target = min(target, max(1, eligible))
    minimum = (target * percent + 99) // 100
    short = len(data["selected"]) < minimum
    data.update(short=short, minimum=minimum, done_percent=percent)
    data.pop("loosen", None)
    if short and (change := loosened(rules, data.get("excluded", {}))):
        data["loosen"] = change[0]
    return short


async def loosen(service: Playlists, owner: str, ident: str) -> None:
    """One new run with the approved rule, atomically replacing the current preview."""
    repo = service.repo
    run = await repo.run(ident)
    mix = await repo.mix(run["mix"], owner)
    current = Definition.model_validate_json(mix["definition"])
    data = run["data"]
    change = loosened(current, data.get("excluded", {}))
    if (
        run["state"] != "preview"
        or not data.get("short")
        or not change
        or change[0] != data.get("loosen")
        or current != Definition.model_validate(data["definition"])
    ):
        raise PlaylistError("That selection has changed. Reload the mix.")
    rules = change[1]
    fresh = {
        "actor": "",
        "publish_after_generation": bool(data.get("publish_after_generation")),
        "enable_after": bool(data.get("enable_after")),
    }
    await service.requests.guard(mix, fresh)
    async with repo.store.transaction() as db:
        await db.execute("UPDATE playlist_runs SET state='discarded' WHERE id=?", [ident])
        await db.execute(
            "UPDATE playlist_mixes SET definition=? WHERE id=? AND owner=?",
            [rules.model_dump_json(), mix["id"], owner],
        )
        await db.execute(
            "INSERT INTO playlist_runs(id,mix,created,state,data) VALUES (?,?,?,'queued',?)",
            [secrets.token_hex(12), mix["id"], time.time(), json.dumps(fresh)],
        )
    service.notify()


async def release_pick(cache: DiscoveryCache, album: CatalogRelease) -> CatalogTrack | None:
    """Keep the pick stable even if the popularity figures change after a play."""
    ident = key("release-pick", str(album.ref))
    await cache.load([ident])
    if ident in cache.saved:
        return next((t for t in album.tracks if str(t.ref) == cache.saved[ident]), None)
    # Public counts already saved by discovery. A tie (including no evidence)
    # favors the earlier track. No extra service receives an album's track list.
    counts = [key("popularity", t.artist, t.title) for t in album.tracks]
    await cache.load(counts)
    best = max(range(len(counts)), key=lambda i: cache.saved.get(counts[i], 0))
    pick = album.tracks[best]
    cache.keep(ident, str(pick.ref), RELEASE_DAYS)
    return pick


async def from_artists(
    service: Playlists,
    connection: Connection,
    rules: Definition,
    edits: Edits | None,
    *,
    retained: list[Track] | None = None,
    exclude: set[str] | None = None,
) -> tuple[list[Track], bool]:
    """One recording per ranked release. Keep its identity even after publication
    makes an album a library item. The rolling inbox retires that pick after a play,
    without substituting every other track on the same album in turn.
    """
    releases = service.new_releases
    taste = service.taste
    catalog = service.catalog
    if not releases or not releases.available or not taste or not catalog:
        raise PlaylistError("New releases need a catalog and a release window.")
    owner = connection.user_id
    status = await releases.status(owner)
    if not status.enabled:
        raise PlaylistError("Turn on New releases before starting this mix.")
    if status.state == "sign_in":
        raise PlaylistError("Sign in again to check for new releases.")
    if not status.checked_at or status.checking or status.state:
        raise WaitingForReleases("New releases are still updating. Try again later.")
    settings = await taste.steering.settings(owner)
    rolling = settings.new_music == "rolling"
    days = RELEASE_DAYS if rolling else 7
    first = releases.today() - timedelta(days=days - 1)
    heard: set[str] = set()
    if rolling and not settings.stop_learning:
        rows = await service.repo.store.fetchall(
            "SELECT DISTINCT song_id FROM taste_plays WHERE owner_id=? AND played_at>=?",
            [owner, time.time() - RELEASE_DAYS * 86400],
        )
        heard = {str(r[0]) for r in rows}
    saved = await releases.releases(owner)
    ranking = await releases.ranking(owner)
    hidden = await taste.steering.hidden(owner)
    blocked = {fold(g) for g in rules.exclude_genres}
    # A replacement fills one place. Count the rest of the preview toward
    # both caps and keep a changed pick from reusing one of its albums.
    kept = retained or []
    taken = {s.release for s in kept}
    counts = Counter(ranking[ref].artist_id for ref in taken if ref in ranking)
    credits = Counter(fold(s.artist) for s in kept)
    keys = {s.key for s in kept}
    recordings = {code for s in kept for code in recording_isrcs(s)}
    limit = 1 if retained is not None else min(rules.count, RELEASE_LIMIT)
    selected: list[Track] = []
    reads = 0
    unavailable = False
    cache = DiscoveryCache(service.repo.store, local=True)
    for album in sorted(saved, key=lambda a: a.release_date or "", reverse=True):
        day = released(album.release_date)
        rank = ranking.get(str(album.ref))
        if (
            not day
            or day < first
            or not rank
            or str(album.ref) in taken
            or rank.score < RELEASE_MIN_SCORE
            or counts[rank.artist_id] >= min(rules.max_per_artist, RELEASES_PER_ARTIST)
            or hidden.hides(album=album_id(album.ref), artists=[rank.artist_id])
        ):
            continue
        if reads >= MAX_ALBUM_READS:
            unavailable = True
            break
        reads += 1
        if reads % 10 == 0:
            await cache.flush()
        try:
            full = await catalog.album(album.ref.id)
        except CatalogError as exc:
            if exc.kind == "not_found":
                unavailable = True
                continue
            raise
        if full.incomplete or not full.tracks:
            unavailable = True
            continue
        lead = await release_pick(cache, full)
        if lead is None:
            unavailable = True
            continue
        if blocked.intersection(fold(g) for g in (*lead.genres, *full.genres)):
            continue
        options = searched([lead], by_release=False)
        if not options or lead.album != full.ref:
            unavailable = True
            continue
        track = options[0].model_copy(
            update={
                "album": full.title,
                "score": rank.score,
                "reason": rank.reason[:500],
                "genres": genre_names(lead.genres or full.genres),
                "source": "new_releases",
            }
        )
        found = await service.matched_edition(track)
        if not found:
            unavailable = True
            continue
        codes = recording_isrcs(found) | recording_isrcs(track)
        if (
            found.key in keys
            or found.release in taken
            or recordings.intersection(codes)
            or (exclude and exclude.intersection({found.id, found.key, found.release} | codes))
        ):
            continue
        # A played, removed or hidden recording must not come back under another
        # credit on the second release.
        recordings.update(codes)
        keys.add(found.key)
        if edits and edits.leaves_out(found.key, found.id):
            continue
        credit = fold(found.artist)
        if credits[credit] >= rules.max_per_artist:
            continue
        if await taste.steering.hidden_tracks(owner, [track, found]):
            continue
        if heard:
            if found.id in heard or track.id in heard:
                continue
            native = await taste.logs.native(found.id) if taste.logs.native else None
            if native and native in heard:
                continue
        counts[rank.artist_id] += 1
        credits[credit] += 1
        selected.append(found)
        if len(selected) >= limit:
            break
    # Never erase a previous edition on the strength of missing catalog data.
    await cache.flush()
    return selected, rolling and not unavailable


class WaitingForReleases(PlaylistError):
    """The first ranking is being built in the background."""

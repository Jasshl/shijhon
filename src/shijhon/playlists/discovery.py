"""Taste-based discovery selections and read-only song suggestions.

Resolve the ranked choices first. Consult the reserve only for misses or to give
an optional AI curator alternatives. Reading suggestions never asks the catalog.
"""

from __future__ import annotations

import json
import time
from collections import Counter
from typing import TYPE_CHECKING, Any

import anyio

from shijhon.matching.normalize import fold, lead_credit
from shijhon.playlists import candidates
from shijhon.playlists.discovery_cache import key as cache_key
from shijhon.playlists.edits import Edits
from shijhon.playlists.model import Connection, Definition, Suggestion, Track, music_key
from shijhon.playlists.presets import bounded, fits, played
from shijhon.playlists.resolve import recording_isrcs
from shijhon.taste.feedback import Learning, learning
from shijhon.taste.ranking import Pick, Plan, WeeklyBalance, rank
from shijhon.taste.steering import Hidden, Levels
from shijhon.taste.tuning import DAY

if TYPE_CHECKING:
    from shijhon.playlists.service import Playlists


async def history_inputs(
    service: Playlists, connection: Connection, definition: Definition, mix_id: str
) -> tuple[list[dict[str, Any]], int, set[str], set[str]]:
    """Use the same play and publication windows for generation and a replacement."""
    if definition.preset == "on_repeat" and connection.listens_source == "shijhon":
        # An all-time count backfilled at the last play is not a recent play count.
        listens, first = await service.history.sync(connection, observed_only=True)
        if service.taste:
            ignored = await service.taste.exclusions.current(connection.user_id)
            listens = await ignored.filter(listens)
    else:
        listens, first = await service.history.sync(connection)
    now = time.time()
    previous = (
        await service.repo.store.fetchall(
            "SELECT data FROM playlist_runs WHERE mix=? AND state='published' AND created>=?",
            [mix_id, now - definition.repeat_days * DAY],
        )
        if definition.repeat_days
        else []
    )

    def windows() -> tuple[set[str], set[str]]:
        cutoff = now - definition.exclude_days * DAY
        recent = {
            music_key(s["artist"], s["title"])
            for s in listens
            if definition.exclude_days and s["at"] >= cutoff
        }
        repeats = {
            Track.model_validate(s).key
            for row in previous
            for s in json.loads(row["data"]).get("selected", [])
        }
        return recent, repeats

    recent, repeats = await anyio.to_thread.run_sync(windows)
    return listens, first, recent, repeats


async def _plan(
    service: Playlists,
    connection: Connection,
    definition: Definition,
    listens: list[dict[str, Any]],
    *,
    exclude: set[str],
    edits: Edits | None = None,
    local: bool = False,
    playable: bool = False,
    sources: list[str] | None = None,
    capped: set[str] | None = None,
    weekly: candidates.WeeklyArtists | None = None,
) -> Plan:
    owner = connection.user_id
    taste = service.taste
    if taste and bounded(definition) and taste.steering.stopped(owner):
        # These mixes need to know whether or when the listener played a song.
        # Looking up more recommendations cannot supply that information.
        return Plan([], [], {})
    learned = await learning(taste, owner) if taste else Learning()
    if not taste and definition.preset in ("on_repeat", "rediscover"):
        songs = await anyio.to_thread.run_sync(played, definition, listens)
    else:
        songs = await candidates.candidates(
            service,
            connection,
            definition,
            listens,
            local=local,
            playable=playable,
            loves=learned.loves,
            weekly=weekly,
        )
        if not taste and definition.preset == "daily_mix":
            songs.extend(await anyio.to_thread.run_sync(played, definition, listens))
    if local:
        if playable and taste:
            # A Love can also be present as a regular library or catalog candidate.
            exclude.update(
                choice.item_id
                for choice in await taste.steering.entries(owner)
                if choice.action == "love"
            )
        songs = [
            song
            for song in songs
            if (not sources or song.source in sources)
            and (not playable or (song.track is not None and not song.loved))
        ]
        if taste and taste.steering.hidden_now(owner):
            blocked = await taste.steering.hidden_tracks(owner, [s.track for s in songs if s.track])
            songs = [s for s in songs if not s.track or s.track.id not in blocked]
    levels = await taste.steering.levels(owner) if taste else Levels()
    hidden = taste.steering.hidden_now(owner) if taste else Hidden()

    def choose() -> Plan:
        pool = [s for s in songs if fits(definition, s)] if definition.preset else songs
        if capped is not None:
            pool = [
                s
                for s in pool
                if (s.weekly_lead or lead_credit(s.wanted["artist"])) not in capped
                and not (s.track and recording_isrcs(s.track) & exclude)
            ]
        return rank(
            pool,
            definition,
            learned,
            levels,
            hidden,
            exclude=exclude,
            edits=edits,
            reserve=not local,
        )

    # Scoring and spreading a large library pool must not block an app request.
    return await anyio.to_thread.run_sync(choose)


def _track(pick: Pick, track: Track, *, suggestion: bool = False) -> Track:
    """Attach the same explanation and evidence to previews and published choices."""
    song = pick.candidate
    numbers = pick.numbers.copy()
    if suggestion:
        if song.new_song is not None:
            numbers["new_song"] = float(song.new_song)
        if song.last_played is not None:
            numbers["last_played"] = song.last_played
    reason = song.reason or song.wanted.get("reason") or track.reason
    if song.loved:
        reason = "You loved this in Tune your taste."
    return track.model_copy(
        update={
            "score": pick.score,
            "reason": reason[:500],
            "unfamiliar": song.new_artist,
            "source": song.source,
            "numbers": numbers,
        }
    )


async def suggestions(
    service: Playlists,
    connection: Connection,
    count: int,
    *,
    dial: int = 50,
    sources: list[str] | None = None,
    seed_artists: list[str] | None = None,
    seed_songs: list[Suggestion] | None = None,
    exclude: list[str] | None = None,
    playable: bool = False,
) -> list[Track]:
    """Local candidates only. An unresolved name has no ID and cannot be previewed."""
    definition = Definition(
        count=count,
        unfamiliar_percent=dial,
        seed_artists=seed_artists or [],
        seed_songs=seed_songs or [],
    )
    plan = await _plan(
        service,
        connection,
        definition,
        [],
        exclude=set(exclude or []),
        local=True,
        playable=playable,
        sources=sources,
    )
    result = []
    for pick in plan.chosen:
        song = pick.candidate
        track = song.track
        if track is None:
            wanted = song.wanted
            track = Track(
                id="",
                artist=wanted["artist"],
                title=wanted["title"],
                album=wanted.get("album") or "",
            )
        result.append(_track(pick, track, suggestion=True))
    return result


def _lookup_key(owner: str, pick: Pick) -> str:
    """Keep exact recording constraints stable when the same pool is ranked again."""
    song = pick.candidate
    return cache_key(
        "resolution",
        owner,
        song.source,
        song.track.id if song.track else "",
        song.track.release if song.track else "",
        sorted((k, v) for k, v in song.wanted.items() if k not in ("score", "reason", "support")),
    )


async def _resolve(
    service: Playlists, connection: Connection, pick: Pick, lookups: dict[str, Any]
) -> Track | None:
    song = pick.candidate
    found = song.track
    if found is not None and not found.release:
        return _track(pick, found)
    key = _lookup_key(connection.user_id, pick)
    if key in lookups:
        saved = lookups[key]
        if saved is None:
            return None
        found = Track.model_validate(saved["track"])
        if not saved["check_edition"]:
            return _track(pick, found)

    def remember(track: Track | None, *, check_edition: bool = False) -> None:
        # Bound the entire run even when the candidate pool changes between retries.
        lookups[key] = (
            {"track": track.model_dump(mode="json"), "check_edition": check_edition}
            if track
            else None
        )
        while len(lookups) > service.settings.candidate_limit:
            lookups.pop(next(iter(lookups)))

    if found is None:
        wanted = {
            **song.wanted,
            "score": pick.score,
            "reason": song.reason[:500],
            "discovery": True,
        }
        if wanted.get("lastfm", True) and service.history.lastfm_key(connection) is not None:
            wanted = await service.history.info(connection, wanted)
        found = await service.resolver.resolve(connection, wanted)
    if found is not None and found.release:
        # This second catalog operation can encounter its own rate limit.
        remember(found, check_edition=True)
        found = await service.matched_edition(found)
    remember(found)
    return _track(pick, found) if found else None


async def discover(
    service: Playlists,
    connection: Connection,
    definition: Definition,
    listens: list[dict[str, Any]],
    *,
    recent: set[str],
    repeats: set[str],
    edits: Edits | None,
    diagnostics: dict[str, int] | None = None,
    progress: dict[str, Any] | None = None,
    retained: list[Track] | None = None,
    exclude: set[str] | None = None,
) -> tuple[list[Track], int]:
    """Select up to the requested count. A catalog wait must reach the run scheduler."""
    owner = connection.user_id
    taste = service.taste
    if taste and taste.steering.stopped(owner):
        listens, recent = [], set()
    artists: Counter[str] = Counter()
    weekly = candidates.WeeklyArtists() if definition.preset == "discover_weekly" else None
    capped = None
    omit = set(exclude or ())
    if retained is not None:
        # A preview swap keeps every other song exactly where the listener put it,
        # even when this is the only song in the preview.
        definition = definition.model_copy(update={"count": 1})
        for track in retained:
            artists[
                weekly.lead(track.artist, track.id) if weekly else lead_credit(track.artist)
            ] += 1
            omit.update((track.key, track.id))
            omit.update(recording_isrcs(track))
        capped = {a for a, count in artists.items() if count >= definition.max_per_artist}
    exclude = recent | repeats | omit
    genres = {fold(g) for g in definition.exclude_genres}
    plan = await _plan(
        service,
        connection,
        definition,
        listens,
        exclude=exclude,
        edits=edits,
        capped=capped,
        weekly=weekly,
    )
    skipped = 0
    budget = service.settings.candidate_limit
    lookups = progress.setdefault("discovery", {}) if progress is not None else {}
    chosen: dict[int, Track] = {}
    accepted: list[Pick] = []
    seen: set[str] = set()
    seen_ids: set[str] = set()

    async def resolve(batch: dict[int, Pick]) -> None:
        nonlocal skipped, budget
        matches: dict[int, Track] = {}
        # A library recording already has its ID and needs no search.
        for i in sorted(batch, key=lambda n: batch[n].candidate.track is None):
            pick = batch[i]
            if artists[pick.artist] >= definition.max_per_artist:
                plan.blocked[pick.key] = pick.artist
                continue
            # A reserve song may have hit the original artist cap. Its actual
            # availability and resolved credit take precedence over that guess.
            plan.blocked.pop(pick.key, None)
            if pick.candidate.track is None:
                if budget <= 0:
                    skipped += 1
                    continue
                budget -= 1
            song = await _resolve(service, connection, pick, lookups)
            if song:
                matches[i] = song
            else:
                skipped += 1
        hidden = (
            await taste.steering.hidden_tracks(owner, list(matches.values())) if taste else set()
        )
        for i in sorted(matches):
            track = matches[i]
            # A search or a better edition can change the lead. Check the
            # recording that will actually be published, including substitutes.
            if weekly and weekly.familiar(track.artist, track.id):
                continue
            artist = weekly.lead(track.artist, track.id) if weekly else lead_credit(track.artist)
            if (
                track.key in seen
                or track.id in seen_ids
                or track.id in omit
                or (omit and recording_isrcs(track) & omit)
                or track.id in hidden
                or (genres and any(fold(g) in genres for g in track.genres))
                or (edits is not None and edits.leaves_out(track.key, track.id))
            ):
                continue
            if track.key in exclude or artists[artist] >= definition.max_per_artist:
                plan.blocked[track.key] = artist
                continue
            chosen[i] = track
            if weekly:
                accepted.append(batch[i])
            seen.add(track.key)
            seen_ids.add(track.id)
            artists[artist] += 1

    await resolve(dict(enumerate(plan.chosen)))
    reserve = plan.reserve
    while reserve and len(chosen) < len(plan.chosen):
        batch = {}
        # A failed lookup frees its starting artist's place. Count only successful
        # matches plus this batch so a different source can supply a better fit.
        balance = WeeklyBalance(definition.count) if weekly else None
        if balance:
            for pick in accepted:
                balance.take(pick.candidate)
        for i, original in enumerate(plan.chosen):
            if i in chosen or not reserve:
                continue
            # A miss should not change the dial or a source's share when that source
            # has a replacement. Other groups can lend a place when it does not.
            best = min(
                range(len(reserve)),
                key=lambda j: (
                    balance.priority(reserve[j].candidate) if balance else 0,
                    reserve[j].group != original.group,
                    reserve[j].candidate.channel != original.candidate.channel,
                ),
            )
            batch[i] = reserve.pop(best)
            if balance:
                balance.take(batch[i].candidate)
        await resolve(batch)

    selected = [chosen[i] for i in sorted(chosen)]
    if diagnostics is not None:
        # A single change can only help when the other rules would still pass.
        diagnostics.update(max_per_artist=0, exclude_days=0, repeat_days=0)
        if bounded(definition):
            diagnostics["eligible_count"] = len(plan.chosen)
        for key, artist in plan.blocked.items():
            if key in seen:
                continue
            if artists[artist] >= definition.max_per_artist:
                if key not in exclude:
                    diagnostics["max_per_artist"] += 1
            elif key in recent and key not in repeats:
                diagnostics["exclude_days"] += 1
            elif key in repeats and key not in recent:
                diagnostics["repeat_days"] += 1
    if not definition.ai or not selected:
        return selected, skipped

    # A Tune reaction guarantees a place. A model can choose and order the rest,
    # subject to the share achievable with this pool and the user's artist cap.
    pinned = [s for s in selected if s.source == "love"]
    options = [s for s in selected if s.source != "love"]
    if not options:
        return pinned, skipped
    count = len(options)
    percent = sum(s.unfamiliar for s in options) * 100 // count
    spec = definition.model_copy(update={"count": count, "unfamiliar_percent": percent})
    if reserve:
        start = len(plan.chosen)
        await resolve(dict(enumerate(reserve, start)))
        options.extend(song for i, song in chosen.items() if i >= start)
    curated = await service.curator.select(
        connection, spec, options, edits=edits.shown() if edits is not None else {}
    )
    return pinned + curated, skipped

"""Experimental genre strengths for Your taste and agents, from local song tags."""

from __future__ import annotations

import json
from collections import Counter

from shijhon.matching.normalize import fold
from shijhon.taste import Taste, library

SAMPLE = 500  # per signal, so one large import cannot displace every recent play


async def genres(taste: Taste, owner: str, *, limit: int = 30) -> list[tuple[str, float]]:
    """Strongest genres first. Divide a song's weight between its tags."""
    settings = await taste.steering.settings(owner)
    store, scope = taste.store, taste.profiles.library_id
    signals: Counter[str] = Counter()
    if not settings.stop_learning:
        excluded = await taste.exclusions.current(owner)
        plays = await store.fetchall(
            "SELECT song_id FROM taste_plays WHERE owner_id=?"
            " AND song_id NOT IN (SELECT value FROM json_each(?)) ORDER BY played_at DESC LIMIT ?",
            [owner, json.dumps(sorted(excluded.songs)), SAMPLE],
        )
        signals.update(str(row[0]) for row in plays)
    favorites = await store.fetchall(
        "SELECT item_id FROM collection_favorites WHERE owner_id=? AND library_id=?"
        " AND kind='song' LIMIT ?",
        [owner, scope, SAMPLE],
    )
    signals.update(str(row[0]) for row in favorites)
    if settings.rating_steering:
        ratings = await store.fetchall(
            "SELECT item_id FROM taste_ratings WHERE owner_id=? AND kind='song'"
            " AND rating>=4 ORDER BY first_seen DESC LIMIT ?",
            [owner, SAMPLE],
        )
        signals.update(str(row[0]) for row in ratings)
    choices = await taste.steering.entries(owner)
    signals.update(e.item_id for e in choices if e.action == "love")
    names: dict[str, str] = {}
    weights: dict[str, float] = {}
    hidden = taste.steering.hidden_now(owner)
    for song in (await library.songs(store, scope, signals)).values():
        if hidden.hides(song.song_id, song.album_id, (ident for ident, _ in song.artists)):
            continue
        tags = {fold(g): g for g in song.genres if fold(g)}
        for key, name in tags.items():
            names.setdefault(key, name)
            weights[key] = weights.get(key, 0) + signals[song.song_id] / len(tags)
    levels = await taste.steering.levels(owner)
    for choice in choices:
        if choice.kind != "genre":
            continue
        key = choice.item_id
        names.setdefault(key, choice.name or key)
        weights[key] = max(weights.get(key, 0), 1.0) * levels.genres.get(key, 1)
    ranked = sorted(weights, key=lambda g: (-weights[g], g))
    return [(names[g], round(weights[g], 3)) for g in ranked[:limit]]

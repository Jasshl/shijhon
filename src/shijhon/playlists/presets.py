"""Ready-made discovery mixes. Each is opt-in and keeps its selection rules on refresh."""

from __future__ import annotations

import time
from collections import Counter
from typing import TYPE_CHECKING, Any

from shijhon.playlists.candidates import Candidate
from shijhon.playlists.model import Definition, music_key
from shijhon.taste.tuning import DAY, FORGOTTEN_DAYS, HALF_LIFE_DAYS

if TYPE_CHECKING:
    from shijhon.playlists.candidates import _Library, _Taste

REPEAT_WINDOW = 30

PRESETS = {
    "discover_weekly": "Discover Weekly",
    "daily_mix": "Daily Mix",
    "on_repeat": "On Repeat",
    "rediscover": "Rediscover",
    "hidden_gems": "Hidden Gems",
}


def preset_definition(key: str) -> Definition:
    """Make an independent, editable definition for a requested preset."""
    settings: dict[str, dict[str, str | int]] = {
        "discover_weekly": {"max_per_artist": 1, "unfamiliar_percent": 85},
        "daily_mix": {
            "cadence": "daily",
            "unfamiliar_percent": 35,
            "exclude_days": 1,
            "repeat_days": 3,
        },
        "on_repeat": {
            "cadence": "daily",
            "max_per_artist": 5,
            "exclude_days": 0,
            "repeat_days": 0,
        },
        "rediscover": {"exclude_days": FORGOTTEN_DAYS},
        "hidden_gems": {},
    }
    return Definition.model_validate({"name": PRESETS[key], "preset": key, **settings[key]})


def bounded(rules: Definition) -> bool:
    """An unedited personal pool may have fewer songs than the standard mix size."""
    return rules.preset in (
        "on_repeat",
        "rediscover",
        "hidden_gems",
    ) and rules == preset_definition(rules.preset).model_copy(
        update={
            "name": rules.name,
            "cadence": rules.cadence,
            "review_before_publishing": rules.review_before_publishing,
        }
    )


def played(
    rules: Definition,
    listens: list[dict[str, Any]],
    lib: _Library | None = None,
    profile: _Taste | None = None,
) -> list[Candidate]:
    """Count each recording once, preserving the most recent edition and its play date.

    The account's chosen history supplies the counts. Navidrome has only a lifetime
    count and the last play, so never claim a specific number of plays in a window.
    """
    now = time.time()
    recent = rules.preset == "on_repeat"
    old = rules.preset == "rediscover"
    counts: Counter[str] = Counter()
    examples: dict[str, dict[str, Any]] = {}
    latest: dict[str, float] = {}
    for play in listens:
        at = play["at"]
        if recent and at < now - REPEAT_WINDOW * DAY:
            continue
        key = music_key(play["artist"], play["title"])
        counts[key] += play.get("plays", 1)
        if at > latest.get(key, 0):
            latest[key] = at
            examples[key] = play

    # A previous play can outlive the window imported from the chosen service.
    if old and lib:
        for key, at in lib.played.items():
            if key not in latest:
                latest[key] = at
                examples[key] = lib.by_key[key].wanted
                counts[key] = 1

    result = []
    for key in sorted(latest, key=latest.__getitem__, reverse=True):
        at = max(latest[key], profile.last.get(key, 0) if profile else 0)
        age = (now - at) / DAY
        if old and age < rules.exclude_days:
            continue
        play = examples[key]
        native = None
        if lib:
            native = lib.by_id.get(play.get("id", "")) or lib.by_key.get(key)
        track = native.track if native else None
        favorite = bool(track and lib and track.id in lib.favorites)
        score = float(counts[key])
        if recent:
            reason = "Among your most played recent songs"
        elif old:
            score += 1 if favorite else 0
            reason = (
                "A favorite you haven't played lately" if favorite else "A song you used to play"
            )
        else:
            score *= 2 ** (-max(0, age) / HALF_LIFE_DAYS)
            reason = "From your listening history"
        result.append(
            Candidate(
                {
                    "artist": play["artist"],
                    "title": play["title"],
                    "album": play.get("album", ""),
                    "duration": play.get("duration", 0),
                    "lastfm": False,
                    "score": score,
                },
                "forgotten" if old else "played",
                track=track,
                reason=reason,
                last_played=at,
                new_song=False,
            )
        )
    return result


def fits(rules: Definition, song: Candidate) -> bool:
    """Keep the premise of a preset even when its preferred source runs short."""
    if rules.preset == "discover_weekly":
        return song.new_artist and song.new_song is not False
    if rules.preset == "hidden_gems":
        return song.new_song is True and (
            song.album_played or (not song.new_artist and song.affinity > 0)
        )
    if rules.preset == "on_repeat":
        return song.source == "played"
    if rules.preset == "rediscover":
        return song.source == "forgotten"
    return True

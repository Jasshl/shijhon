"""Plan a mix from its local candidate pool, before looking up recordings.

The dial divides places between kinds of music. Only sources offering new artists
compete for learned shares. A score orders songs *within* their source. It never lets
a large pool with plentiful metadata crowd out a smaller source.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from itertools import product
from typing import TYPE_CHECKING

from shijhon.matching.normalize import artist_names, fold, lead_credit
from shijhon.playlists.model import Definition, music_key
from shijhon.taste.steering import Hidden, Levels
from shijhon.taste.tuning import (
    DIAL,
    GROUPS,
    IGNORED_PENALTY,
    SOUND_PENALTY,
    SOUND_WINDOW,
    TAG_MATCH,
    WEEKLY_LARGE_AUDIENCE,
    WEEKLY_LARGE_INTERVAL,
    WEEKLY_SEED_INTERVAL,
)

if TYPE_CHECKING:
    from shijhon.playlists.candidates import Candidate
    from shijhon.playlists.edits import Edits
    from shijhon.taste.feedback import Learning


@dataclass(frozen=True, slots=True)
class Pick:
    candidate: Candidate
    key: str
    artist: str
    group: str
    score: float
    numbers: dict[str, float]


@dataclass(frozen=True)
class Plan:
    chosen: list[Pick]
    reserve: list[Pick]
    # One lead credit per recording that a shorter time window or higher artist
    # cap might admit. Recheck against the actual artists after resolution.
    blocked: dict[str, str]


def _spread(counts: dict[str, int]) -> list[str]:
    """Evenly space each group's places across the list, preserving ties."""
    places = [((i + 0.5) / count, group) for group, count in counts.items() for i in range(count)]
    return [group for _, group in sorted(places, key=lambda p: p[0])]


def _slots(count: int, percent: int) -> list[str]:
    """Round by largest remainder so even a short mix gets exactly its requested size."""
    dial = min(DIAL, key=lambda d: abs(d - percent))
    shares = dict(zip(GROUPS, DIAL[dial], strict=True))
    slots = {name: share * count // 100 for name, share in shares.items()}
    order = sorted(shares, key=lambda name: shares[name] * count % 100, reverse=True)
    for name in order[: count - sum(slots.values())]:
        slots[name] += 1
    return _spread(slots)


def _group(song: Candidate, definition: Definition) -> str:
    if song.loved:
        return "love"
    if definition.preset == "discover_weekly":
        # All eligible leads are new. A familiar connection belongs in the
        # smaller shares even when the song came from a similarity search.
        if song.album_played:
            return "library"
        if song.familiar_guest or song.source == "deeper":
            return "deeper"
    if song.new_artist:
        return "new"
    if song.source in ("library", "forgotten"):
        return song.source
    return "deeper"


def _features(song: Candidate) -> dict[str, float]:
    """The ten observations saved with each exposure, before any selection penalties."""
    return {
        "pop": math.log10(1 + max(0, song.popularity)),
        "lib": float(song.track is not None and not song.track.release),
        "aff": song.affinity,
        "tag": song.tag,
        "album_played": float(song.album_played),
        "new_artist": float(song.new_artist),
        "sim": math.log1p(max(0, song.similarity)),
        "support": math.log1p(max(0, song.support)),
        "nbr": song.neighbor,
        "momentum": math.log1p(max(0, song.momentum)),
    }


def _score(song: Candidate, numbers: dict[str, float], levels: Levels, ignored: bool) -> float:
    # Each source supplies its own evidence. For deeper songs the position in the
    # artist's top songs matters, for similar artists their proximity also counts.
    evidence = max(0.0, float(song.wanted.get("score", 0)))
    if song.source == "library":
        # Affinity leads. Started songs on this album and popularity break close ties.
        evidence = max(0, song.affinity) + 0.1 * math.log1p(evidence) + 0.01 * numbers["pop"]
    elif song.source == "deeper":
        evidence *= max(0, song.affinity)
    elif song.source == "together":
        evidence = song.similarity or evidence
    # Compress large play counts so a different sound can win a close choice.
    score = 1 + math.log1p(evidence) + TAG_MATCH * song.tag
    # Library and deeper songs already use the steered artist affinity above.
    # The other sources use independent evidence such as similarity.
    if song.source not in ("library", "deeper", "love"):
        score *= levels.artists.get(song.artist_id, 1.0)
    if levels.genres:
        tags = {fold(t) for t in song.tags}
        if song.track:
            tags.update(fold(t) for t in song.track.genres)
        factors = [levels.genres[t] for t in tags if t in levels.genres]
        if factors:
            score *= sum(factors) / len(factors)
    if song.disliked:
        score /= 1 + max(0, song.disliked)
    return score - IGNORED_PENALTY * ignored


def _similarity(tags: dict[str, float], recent: deque[dict[str, float]]) -> float:
    """Maximum cosine with a recently picked song. Candidate tags have unit length."""
    if not tags:
        return 0
    return max(
        (sum(v * other.get(k, 0) for k, v in tags.items()) for other in recent if other),
        default=0.0,
    )


class WeeklyBalance:
    """Share the same preferences across sources, dial groups and substitutes."""

    def __init__(self, count: int) -> None:
        self.seed_limit = math.ceil(count / WEEKLY_SEED_INTERVAL)
        self.seeds: Counter[str] = Counter()
        self.large_left = max(1, count // WEEKLY_LARGE_INTERVAL)

    @staticmethod
    def reach(song: Candidate) -> float:
        # A rare recording by a widely heard lead still has that lead's audience.
        # Unknown reach is neutral. Avoid rewarding ever smaller audiences.
        if song.listeners is None:
            return 0
        # A quarter point per tenfold difference from 10,000 listeners.
        difference = math.log10(max(1, song.listeners)) - math.log10(10_000)
        return -0.25 * min(2, max(-1, difference))

    def priority(self, song: Candidate) -> int:
        # Repeat a starting artist before drawing more big names. Never discard a
        # playable song solely because the pool is too small to meet a preference.
        if self.large_left <= 0 and (song.listeners or 0) >= WEEKLY_LARGE_AUDIENCE:
            return 2
        if song.seed_artist and self.seeds[song.seed_artist] >= self.seed_limit:
            return 1
        return 0

    def take(self, song: Candidate) -> None:
        if song.seed_artist:
            self.seeds[song.seed_artist] += 1
        if (song.listeners or 0) >= WEEKLY_LARGE_AUDIENCE:
            self.large_left -= 1


class _Source:
    def __init__(self, songs: list[Pick], share: float) -> None:
        self.songs = sorted(songs, key=lambda s: -s.score)
        # Album mates commonly have exactly the same tags. During a draw only
        # the highest eligible song of a given sound can win.
        self.sounds = [frozenset(s.candidate.tags.items()) for s in self.songs]
        self.share = share
        self.taken = 0

    def choose(
        self,
        used: set[str],
        counts: Counter[str],
        limit: int,
        recent: deque[dict[str, float]],
        weekly: WeeklyBalance | None,
        priority: int,
    ) -> Pick | None:
        """Greedily spread sounds. Stop once even an entirely different song can't win."""
        best, value = None, -math.inf
        compared: set[frozenset[tuple[str, float]]] = set()
        for song, sound in zip(self.songs, self.sounds, strict=True):
            if song.score <= value:
                break
            if song.key in used or counts[song.artist] >= limit:
                continue
            adjusted = song.score
            if weekly:
                if weekly.priority(song.candidate) > priority:
                    continue
                adjusted -= 0.3 * weekly.seeds[song.candidate.seed_artist]
                if adjusted <= value:
                    continue
            elif sound in compared:
                continue
            else:
                compared.add(sound)
            adjusted -= SOUND_PENALTY * _similarity(song.candidate.tags, recent)
            if adjusted > value:
                best, value = song, adjusted
        return best


class _Pools:
    def __init__(self, rows: list[Pick], learned: Learning, weekly: WeeklyBalance | None) -> None:
        self.weekly = weekly
        groups: dict[str, dict[str, list[Pick]]] = defaultdict(lambda: defaultdict(list))
        for row in rows:
            groups[row.group][row.candidate.channel].append(row)
        self.groups: dict[str, list[_Source]] = {}
        for group, sources in groups.items():
            shares = learned.shares(sources) if group == "new" else {}
            self.groups[group] = [
                _Source(songs, shares.get(name, 1 / len(sources)))
                for name, songs in sources.items()
            ]
        self.used: set[str] = set()

    def draw(self, places: list[str], limit: int, *, kept: tuple[Pick, ...] = ()) -> list[Pick]:
        songs = []
        counts = Counter(s.artist for s in kept)
        recent = deque((s.candidate.tags for s in kept), maxlen=SOUND_WINDOW)
        exhausted: set[tuple[_Source, int]] = set()
        for place in places:
            # Give an empty group's places to the next more familiar group first.
            order: tuple[str, ...]
            if place == "love":
                order = ("love",)
            else:
                i = GROUPS.index(place)
                order = (*reversed(GROUPS[: i + 1]), *GROUPS[i + 1 :])
            for priority, group in product(range(3 if self.weekly else 1), order):
                sources = self.groups.get(group, [])
                # The source furthest behind its share goes next. Equal shares rotate.
                total = sum(s.taken for s in sources) + 1
                for source in sorted(sources, key=lambda s: s.taken - s.share * total):
                    if (source, priority) in exhausted:
                        continue
                    song = source.choose(self.used, counts, limit, recent, self.weekly, priority)
                    if song is None:
                        exhausted.add((source, priority))
                        continue
                    if self.weekly:
                        self.weekly.take(song.candidate)
                    self.used.add(song.key)
                    counts[song.artist] += 1
                    recent.append(song.candidate.tags)
                    source.taken += 1
                    songs.append(song)
                    break
                else:
                    continue
                break
        return songs


def rank(
    candidates: list[Candidate],
    definition: Definition,
    learned: Learning,
    levels: Levels,
    hidden: Hidden,
    *,
    exclude: set[str],
    edits: Edits | None = None,
    reserve: bool = True,
) -> Plan:
    """Filter before scoring. Remember every source of a song even if picked once."""
    via: dict[str, set[str]] = defaultdict(set)
    rows = []
    blocked: dict[str, str] = {}
    weekly = WeeklyBalance(definition.count) if definition.preset == "discover_weekly" else None
    genres = {fold(g) for g in definition.exclude_genres}
    for song in candidates:
        artist = song.wanted["artist"]
        lead = song.weekly_lead or lead_credit(artist)
        key = music_key(artist, song.wanted["title"])
        ident = song.track.id if song.track else ""
        if edits and edits.leaves_out(key, ident):
            continue
        if hidden.hides(ident, song.album_id, (song.artist_id, *song.artist_ids)):
            continue
        if hidden.artist_names and hidden.artist_names.intersection(artist_names(artist)):
            continue
        if genres and (
            any(fold(t) in genres for t in song.tags)
            or (song.track and any(fold(t) in genres for t in song.track.genres))
        ):
            continue
        if key in exclude or (ident and ident in exclude):
            if reserve:
                blocked[key] = lead
            continue
        via[key].add(song.channel)
        numbers = _features(song)
        ignored = key in learned.ignored_keys or ident in learned.ignored
        score = _score(song, numbers, levels, ignored)
        if weekly:
            score += weekly.reach(song)
        rows.append(Pick(song, key, lead, _group(song, definition), score, numbers))

    pools = _Pools(rows, learned, weekly)
    # Love reserves places in the next mix, still subject to its exclusions and cap.
    loves = pools.draw(["love"] * definition.count, definition.max_per_artist)
    places = _slots(definition.count - len(loves), definition.unfamiliar_percent)
    chosen = loves + pools.draw(places, definition.max_per_artist, kept=tuple(loves))
    extra: list[Pick] = []
    if reserve:
        capped = Counter(pick.artist for pick in chosen)
        for row in rows:
            if row.key not in pools.used and capped[row.artist] >= definition.max_per_artist:
                blocked[row.key] = row.artist
        counts = Counter("deeper" if pick.group == "love" else pick.group for pick in chosen)
        places = _spread({g: math.ceil(n / 2) + 2 for g, n in counts.items()})
        extra = pools.draw(places, definition.max_per_artist)
    for pick in (*chosen, *extra):
        if pick.candidate.provider:
            # The displayed category isn't a second source of this recording.
            pick.numbers["provider"] = 1.0
        for source in via[pick.key]:
            pick.numbers[f"via_{source}"] = 1.0
    return Plan(chosen, extra, blocked)

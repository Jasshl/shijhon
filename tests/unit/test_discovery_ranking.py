"""Taste selection with invented songs. No lookup is needed to choose the shortlist."""

from __future__ import annotations

import json
from collections import Counter
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from shijhon.catalog.base import CatalogError
from shijhon.config import PlaylistSettings
from shijhon.playlists import candidates, discovery
from shijhon.playlists.ai import validate
from shijhon.playlists.candidates import Candidate
from shijhon.playlists.edits import Edits
from shijhon.playlists.model import Definition, PlaylistError, Track, music_key
from shijhon.playlists.resolve import Resolver
from shijhon.taste.feedback import Learning
from shijhon.taste.ranking import rank
from shijhon.taste.steering import Hidden, Levels
from tests.unit.test_playlists import connection


def test_related_providers_take_turns_and_credit_shared_recordings_once() -> None:
    first = [song(i, "similar") for i in range(12)]
    second = [song(i, "similar") for i in range(11, 24)]
    for c in second:
        c.provider = "catalog"
    plan = rank(first + second, Definition(count=23), Learning(), Levels(), Hidden(), exclude=set())
    assert len({p.key for p in plan.chosen}) == 23
    assert [p.candidate.channel for p in plan.chosen[:4]] == ["similar", "catalog"] * 2
    match = next(p for p in plan.chosen if p.candidate.wanted["title"] == "Embers 11")
    assert match.numbers["via_similar"] == match.numbers["via_catalog"] == 1


def song(
    i: int, source: str = "together", *, native: bool = False, artist: str = "", tag: str = ""
) -> Candidate:
    fields = {"artist": artist or f"Glass Meadow {i}", "title": f"Embers {i}"}
    return Candidate(
        wanted={**fields, "score": 1.0, "lastfm": False},
        source=source,
        artist_id=f"artist-{i}",
        track=Track(id=f"s{i}", **fields) if native else None,
        tags={tag: 1.0} if tag else {},
        loved=source == "love",
        new_artist=source in ("together", "similar", "sound"),
        reason=f"Compared with seed {i}",
    )


@pytest.mark.parametrize(
    ("dial", "expected"),
    [
        (20, (5, 7, 4, 4)),
        (35, (2, 6, 5, 7)),
        (50, (0, 4, 6, 10)),
        (70, (0, 2, 4, 14)),
        (85, (0, 1, 2, 17)),
    ],
)
def test_dial_sets_group_counts_and_only_new_artists_split_learned_shares(
    dial: int, expected: tuple[int, ...]
) -> None:
    sources = ("forgotten", "library", "deeper", "similar", "together")
    pool = [song(j * 100 + i, source) for j, source in enumerate(sources) for i in range(20)]
    rules = Definition(count=20, unfamiliar_percent=dial)
    learned = Learning(rates={"similar": 0.9, "together": 0.1, "library": 0.05})
    plan = rank(pool, rules, learned, Levels(), Hidden(), exclude=set())
    groups = Counter(s.group for s in plan.chosen)
    assert tuple(groups[g] for g in (*sources[:3], "new")) == expected
    new = [s.candidate.source for s in plan.chosen if s.group == "new"]
    assert new[:3] == ["similar", "together", "similar"]
    assert new.count("similar") == round(len(new) * 0.6)
    assert all(
        {
            "pop",
            "lib",
            "aff",
            "tag",
            "album_played",
            "new_artist",
            "sim",
            "support",
            "nbr",
            "momentum",
        }
        <= pick.numbers.keys()
        for pick in plan.chosen
    )


def test_love_keeps_its_place_and_credits_shared_sources_without_overriding_hides() -> None:
    pool = [
        song(1, "love", native=True, artist="Fern"),
        song(2, "love", native=True),
        song(3, artist="Fern feat. Field"),
        song(4),
        song(4, "sound"),
        song(5, tag="BLUE Wave"),
        song(6),
    ]
    pool[-1].artist_ids = ("artist-6", "hidden-guest")
    rules = Definition(count=5, exclude_genres=["Blue wave"], max_per_artist=1)
    hidden = Hidden(songs=frozenset({"s2"}), artists=frozenset({"hidden-guest"}))
    plan = rank(pool, rules, Learning(), Levels(), hidden, exclude=set())
    assert [s.candidate.wanted["title"] for s in plan.chosen] == ["Embers 1", "Embers 4"]
    numbers = plan.chosen[1].numbers
    assert numbers["via_together"] == numbers["via_sound"] == 1


def test_genre_steering_ignored_songs_and_recent_sound_order_close_choices() -> None:
    pool = [
        song(i, tag=tag) for i, tag in enumerate(["Haze", "Haze", "Tide", "Field", "Spring", "Sea"])
    ]
    ignored = music_key("Glass Meadow 3", "Embers 3")
    learned = Learning(ignored_keys=frozenset({ignored}))
    levels = Levels(genres={"spring": 1.5, "sea": 0.25})
    plan = rank(pool, Definition(count=6), learned, levels, Hidden(), exclude=set())
    assert [p.candidate.wanted["title"] for p in plan.chosen] == [
        "Embers 4",
        "Embers 0",
        "Embers 2",
        "Embers 1",
        "Embers 3",
        "Embers 5",
    ]


def _service(monkeypatch: pytest.MonkeyPatch, pool: list[Candidate]) -> Any:
    monkeypatch.setattr(candidates, "candidates", AsyncMock(return_value=pool))
    return SimpleNamespace(
        settings=PlaylistSettings(),
        taste=None,
        resolver=SimpleNamespace(
            resolve=AsyncMock(side_effect=AssertionError("unexpected lookup"))
        ),
    )


@pytest.mark.anyio
async def test_resolve_only_the_best_and_the_needed_reserve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = [song(i) for i in range(100)]
    pool[-1].similarity = 50
    service = _service(monkeypatch, pool)
    calls = []

    async def resolve(owner: Any, wanted: dict[str, Any]) -> Track | None:
        assert wanted["discovery"]
        calls.append(wanted["title"])
        if wanted["title"] == "Embers 1":
            return None
        return Track(id=wanted["title"], artist=wanted["artist"], title=wanted["title"])

    service.resolver.resolve = resolve
    selected, skipped = await discovery.discover(
        service,
        connection(),
        Definition(count=3),
        [],
        recent={music_key("Glass Meadow 0", "Embers 0")},
        repeats={music_key("Glass Meadow 2", "Embers 2")},
        edits=Edits(removed=[Track(id="x", artist="Glass Meadow 3", title="Embers 3")]),
    )
    assert calls == ["Embers 99", "Embers 1", "Embers 4", "Embers 5"]
    assert [s.title for s in selected] == ["Embers 99", "Embers 5", "Embers 4"]
    assert selected[0].reason == "Compared with seed 99"
    assert skipped == 1


@pytest.mark.anyio
async def test_short_mix_identifies_distinct_songs_blocked_by_one_adjustable_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = [
        song(1, native=True, artist="Fern"),
        song(2, artist="Fern feat. Field"),
        song(2, "sound", artist="Fern feat. Field"),
        song(3),
        song(3, "sound"),
        song(4),
        song(5),
        song(6, artist="Fern"),
        song(7, tag="Blue wave"),
        song(8),
        song(9),
        song(10),
        song(11),
    ]
    service = _service(monkeypatch, pool)
    service.resolver.resolve = AsyncMock(
        side_effect=[
            Track(id="s9", artist="Fern", title="A different credit"),
            Track(id="s10", artist="Field", title="A different title"),
            None,
        ]
    )
    removed = Track(id="s8", artist="Glass Meadow 8", title="Embers 8")
    diagnostics: dict[str, int] = {}
    selected, skipped = await discovery.discover(
        service,
        connection(),
        Definition(count=12, max_per_artist=1, exclude_genres=["Blue wave"]),
        [],
        recent={
            music_key("Glass Meadow 3", "Embers 3"),
            music_key("Glass Meadow 5", "Embers 5"),
            music_key("Fern", "Embers 6"),
            music_key("Glass Meadow 7", "Embers 7"),
            music_key("Field", "A different title"),
        },
        repeats={
            music_key("Glass Meadow 4", "Embers 4"),
            music_key("Glass Meadow 5", "Embers 5"),
            removed.key,
        },
        edits=Edits(removed=[removed]),
        diagnostics=diagnostics,
    )
    assert [s.id for s in selected] == ["s1"]
    assert skipped == 1
    assert diagnostics == {"max_per_artist": 2, "exclude_days": 2, "repeat_days": 1}


@pytest.mark.anyio
async def test_exhausted_reserve_is_short_but_a_catalog_wait_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = [song(i) for i in range(100)]
    service = _service(monkeypatch, pool)
    service.resolver.resolve = AsyncMock(return_value=None)
    rules = Definition(count=4)
    diagnostics: dict[str, int] = {}

    async def discover() -> tuple[list[Track], int]:
        return await discovery.discover(
            service,
            connection(),
            rules,
            [],
            recent=set(),
            repeats=set(),
            edits=None,
            diagnostics=diagnostics,
        )

    assert await discover() == ([], 8)
    assert not any(diagnostics.values())
    assert service.resolver.resolve.await_count == 8
    # A real resolver passes the wait through to the scheduler, without spending
    # the reserve on other songs from the same unavailable catalog.
    error = CatalogError("rate_limited", "busy", retry_after=120)
    search = AsyncMock(side_effect=error)
    client = SimpleNamespace(native=SimpleNamespace(library_id=1), call=AsyncMock(return_value={}))
    service.resolver = Resolver(client, SimpleNamespace(search=search))
    with pytest.raises(CatalogError) as caught:
        await discover()
    assert caught.value is error
    search.assert_awaited_once()


@pytest.mark.anyio
async def test_catalog_wait_keeps_hits_misses_and_pending_edition_but_rechecks_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = [song(i) for i in range(1, 7)]
    service = _service(monkeypatch, pool)
    calls = []

    async def resolve(owner: Any, wanted: dict[str, Any]) -> Track | None:
        title = wanted["title"]
        calls.append(title)
        if title == "Embers 2":
            return None
        return Track(
            id=title,
            artist=wanted["artist"],
            title=title,
            genres=["Haze"] if title == "Embers 1" else [],
            release="demo:night" if title == "Embers 3" else "",
        )

    service.resolver.resolve = resolve
    ready = Track(id="edition", artist="Glass Meadow 3", title="Embers 3")
    wait = CatalogError("rate_limited", "busy", retry_after=120)
    service.matched_edition = AsyncMock(side_effect=[wait, ready])
    progress: dict[str, Any] = {}

    async def discover(rules: Definition) -> tuple[list[Track], int]:
        return await discovery.discover(
            service,
            connection(),
            rules,
            [],
            recent=set(),
            repeats=set(),
            edits=None,
            progress=progress,
        )

    with pytest.raises(CatalogError) as caught:
        await discover(Definition(count=4))
    assert caught.value is wait
    assert calls == ["Embers 1", "Embers 2", "Embers 3"]
    # A worker may restart, and refreshed evidence may have reordered the pool.
    progress = json.loads(json.dumps(progress))
    pool[0], pool[1] = pool[1], pool[0]
    pool[2].wanted["score"] = 20
    pool[2].reason = "New evidence"
    selected, skipped = await discover(Definition(count=4, exclude_genres=["haze"]))
    assert skipped == 1
    assert calls == [f"Embers {i}" for i in range(1, 7)]
    assert service.matched_edition.await_count == 2
    assert {s.id for s in selected} == {"edition", "Embers 4", "Embers 5", "Embers 6"}
    assert next(t for t in selected if t.id == "edition").reason == "New evidence"


@pytest.mark.anyio
async def test_saved_lookups_separate_sources_and_recordings_and_stay_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = [song(i) for i in range(30)]
    service = _service(monkeypatch, pool)
    service.settings = PlaylistSettings(candidate_limit=30)
    service.resolver.resolve = AsyncMock(return_value=None)
    progress: dict[str, Any] = {}

    async def discover() -> None:
        await discovery.discover(
            service,
            connection(),
            Definition(count=30),
            [],
            recent=set(),
            repeats=set(),
            edits=None,
            progress=progress,
        )

    await discover()
    pool[-1].source = "similar"
    pool[-2].wanted["album"] = "Long Shadows"
    pool[-3].wanted["isrc"] = "ZZAAA1200001"
    await discover()
    assert service.resolver.resolve.await_count == 33
    assert len(progress["discovery"]) == 30


@pytest.mark.anyio
async def test_check_aliases_after_resolution_and_refill_while_keeping_pinned_love(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = [song(1, "love", native=True), *[song(i) for i in range(2, 18)]]
    service = _service(monkeypatch, pool)
    monkeypatch.setattr(discovery, "learning", AsyncMock(return_value=Learning(loves=("s1",))))
    service.taste = SimpleNamespace(
        steering=SimpleNamespace(
            hidden_now=lambda _: Hidden(),
            hidden_tracks=AsyncMock(return_value={"s2"}),
            stopped=lambda _: False,
            levels=AsyncMock(return_value=Levels()),
        )
    )

    def resolve(owner: Any, wanted: dict[str, Any]) -> Track:
        n = wanted["title"].split()[1]
        return Track(
            id=f"s{n}",
            artist=wanted["artist"],
            title=wanted["title"],
            genres=["Surface"] if n == "3" else [],
        )

    service.resolver.resolve = AsyncMock(side_effect=resolve)

    async def curate(owner: Any, rules: Definition, options: list[Track], **_: Any) -> list[Track]:
        assert rules.count == 2
        assert not {t.id for t in options}.intersection({"s1", "s2", "s3"})
        return options[-2:]

    service.curator = SimpleNamespace(select=curate)
    selected, _ = await discovery.discover(
        service,
        connection(),
        Definition(count=3, ai=True, exclude_genres=["surface"]),
        [],
        recent=set(),
        repeats=set(),
        edits=None,
    )
    assert len(selected) == 3
    assert selected[0].source == "love"
    assert "loved" in selected[0].reason


@pytest.mark.anyio
async def test_local_suggestions_and_playable_tune_do_not_resolve_or_publish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = [song(1, "love", native=True), song(2, native=True), song(3), song(4, native=True)]
    service = _service(monkeypatch, pool)
    picks = await discovery.suggestions(
        service, connection(), 10, sources=["together"], exclude=["s2"]
    )
    assert [s.id for s in picks] == ["", "s4"]
    assert picks[0].numbers["new_song"] == 1
    tune = await discovery.suggestions(service, connection(), 10, playable=True)
    assert [s.id for s in tune] == ["s2", "s4"]
    service.resolver.resolve.assert_not_called()


def test_only_publication_can_take_a_short_mix_and_never_empty_or_repeated() -> None:
    spec = Definition(count=4)
    track = Track(id="s", title="Shade", artist="Tansy Fields")
    with pytest.raises(PlaylistError):
        validate([track], spec)
    validate([track], spec, partial=True)
    with pytest.raises(PlaylistError):
        validate([], spec, partial=True)
    with pytest.raises(PlaylistError):
        validate([track, track], spec, partial=True)

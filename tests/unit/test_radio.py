"""Radio: what is asked of Last.fm and how its answers are read, the lists a radio is put
together from, and how a library artist's similar artists join Navidrome's."""

from __future__ import annotations

import json
import math
import time
from dataclasses import replace
from typing import Any, cast

import anyio
import anyio.lowlevel
import httpx
import pytest
from aiolimiter import AsyncLimiter
from pydantic import SecretStr

from shijhon.catalog.base import Catalog, CatalogError
from shijhon.catalog.model import CatalogRef, CatalogTrack
from shijhon.matching.normalize import fold
from shijhon.playlists import similar
from shijhon.playlists.history import ENDPOINT, History, RefusedKeys
from shijhon.playlists.similar import Similarity, SimilarUnavailable
from shijhon.taste.steering import Hidden
from shijhon.views.additions import CatalogAdditions
from shijhon.views.radio import (
    LOOKUPS,
    MOST_LOOKUPS,
    Radio,
    _distinct,
    _each,
    _first_named,
    _in_turn,
    _lead,
    _merged_artists,
    _Picks,
    _somebody,
    _song_pool,
)
from tests.harness.fake_lastfm import KEY, FakeLastFm

SECRET = SecretStr(KEY)


class Discovery:
    """What the similarity asks through: the discovery's HTTP client and its pace."""

    def __init__(self, lastfm: FakeLastFm, pace: AsyncLimiter | None = None) -> None:
        self.http = httpx.AsyncClient(transport=lastfm.transport())
        self.pace = pace or AsyncLimiter(100, 1)
        self.refusals = RefusedKeys()
        self.listenbrainz = None  # (Last.fm alone here: tests/unit/test_listenbrainz.py)


def similarity(lastfm: FakeLastFm, pace: AsyncLimiter | None = None) -> Similarity:
    return Similarity(cast(History, Discovery(lastfm, pace)))


def test_similar_songs_are_asked_for_by_artist_and_title_and_nothing_else() -> None:
    async def main() -> None:
        lastfm = FakeLastFm()
        lastfm.tracks[("Ana Brandt", "Paper Boats")] = [
            ("Ilse Marek", "Low Tide"),
            ("Ilse Marek", "Low Tide"),  # listed twice: once
            ("Otto Vance", "Harbor Lights"),
        ]
        asking = similarity(lastfm)
        found = (await asking.tracks(SECRET, [("Ana Brandt", "Paper Boats")], 50)).items
        assert found == [("Ilse Marek", "Low Tide"), ("Otto Vance", "Harbor Lights")]
        assert lastfm.requests == [
            {
                "api_key": KEY,
                "method": "track.getSimilar",
                "format": "json",
                "autocorrect": "1",
                "artist": "Ana Brandt",
                "track": "Paper Boats",
                "limit": "50",
            }
        ]
        # A song Last.fm does not know has no similar songs: that is an answer.
        assert (await asking.tracks(SECRET, [("Ana Brandt", "Unheard")], 50)).items == []
        assert (await asking.tracks(SECRET, [("Ana Brandt", "Paper Boats")], 1)).items == found[:1]
        assert asking.requests == 3

    anyio.run(main)


def test_similar_artists_are_asked_for_by_name() -> None:
    async def main() -> None:
        lastfm = FakeLastFm()
        lastfm.artists["Ana Brandt"] = ["Ilse Marek", "Otto Vance", "Ilse Marek"]
        asking = similarity(lastfm)
        assert (await asking.artists(SECRET, "Ana Brandt", 15)).items == [
            "Ilse Marek",
            "Otto Vance",
        ]
        assert lastfm.requests[0] == {
            "api_key": KEY,
            "method": "artist.getSimilar",
            "format": "json",
            "autocorrect": "1",
            "artist": "Ana Brandt",
            "limit": "15",
        }
        assert (await asking.artists(SECRET, "Nobody Heard", 15)).items == []

    anyio.run(main)


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        # One item comes as an object, not a list.
        ({"similartracks": {"track": {"name": "Low Tide", "artist": {"name": "Ilse Marek"}}}},
         [("Ilse Marek", "Low Tide")]),
        # An artist as plain text; entries without an artist or a title are left out.
        ({"similartracks": {"track": [{"name": "Low Tide", "artist": "Ilse Marek"},
                                      {"name": "", "artist": {"name": "Ilse Marek"}},
                                      {"name": "Untitled"}, "junk", None]}},
         [("Ilse Marek", "Low Tide")]),
        # Names with line breaks or controls are never search terms; spaces are joined.
        ({"similartracks": {"track": [{"name": "Low‮Tide", "artist": {"name": "Ilse"}},
                                      {"name": "Low   Tide ", "artist": {"name": " Ilse  M "}}]}},
         [("Ilse M", "Low Tide")]),
        ({"similartracks": {"track": []}}, []),
        ({"similartracks": {}}, []),
    ],
)  # fmt: skip
def test_the_shapes_lastfm_answers_in(answer: dict[str, Any], expected: list[Any]) -> None:
    async def main() -> None:
        lastfm = FakeLastFm()
        lastfm.body = json.dumps(answer).encode()
        assert (
            await similarity(lastfm).tracks(SECRET, [("Ana Brandt", "Paper Boats")], 50)
        ).items == expected

    anyio.run(main)


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        b'{"similartracks": "none"}',
        b'{"error": 29, "message": "Rate limit exceeded"}',
        pytest.param(
            b'{"similartracks": {"track": []}, "padding": "' + b"x" * similar.BODY_LIMIT + b'"}',
            id="oversized",
        ),
    ],
)
def test_an_answer_that_is_none_is_unavailable_never_an_empty_list(body: bytes) -> None:
    async def main() -> None:
        lastfm = FakeLastFm()
        lastfm.body = body
        with pytest.raises(SimilarUnavailable):
            await similarity(lastfm).tracks(SECRET, [("Ana Brandt", "Paper Boats")], 50)
        with pytest.raises(SimilarUnavailable):
            await similarity(lastfm).artists(SECRET, "Ana Brandt", 15)

    anyio.run(main)


def test_a_failing_or_slow_lastfm_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    async def main() -> None:
        lastfm = FakeLastFm()
        lastfm.tracks[("Ana Brandt", "Paper Boats")] = [("Ilse Marek", "Low Tide")]
        lastfm.status = 503
        with pytest.raises(SimilarUnavailable):
            await similarity(lastfm).tracks(SECRET, [("Ana Brandt", "Paper Boats")], 50)
        # An error status is no answer, whatever its body says.
        lastfm.body = b'{"similartracks": {"track": []}, "similarartists": {"artist": []}}'
        with pytest.raises(SimilarUnavailable):
            await similarity(lastfm).tracks(SECRET, [("Ana Brandt", "Paper Boats")], 50)
        with pytest.raises(SimilarUnavailable):
            await similarity(lastfm).artists(SECRET, "Ana Brandt", 15)
        lastfm.body = None
        lastfm.status, lastfm.delay = 200, 5.0
        monkeypatch.setattr(similar, "SIMILAR_SECONDS", 0.2)
        started = anyio.current_time()
        with pytest.raises(SimilarUnavailable):
            await similarity(lastfm).tracks(SECRET, [("Ana Brandt", "Paper Boats")], 50)
        assert anyio.current_time() - started < 2.0

        async def unreachable(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("no route", request=request)

        asking = similarity(lastfm)
        asking.history.http = httpx.AsyncClient(transport=httpx.MockTransport(unreachable))
        with pytest.raises(SimilarUnavailable):
            await asking.artists(SECRET, "Ana Brandt", 15)

    anyio.run(main)


def test_requests_go_to_lastfm_at_the_discovery_s_pace() -> None:
    """The pace is the discovery's own: both together stay within it."""

    async def main() -> None:
        lastfm = FakeLastFm()
        lastfm.artists["Ana Brandt"] = ["Ilse Marek"]
        seen: list[str] = []

        async def note(request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url.copy_with(query=None)))
            return await lastfm(request)

        pace = AsyncLimiter(2, 0.6)
        asking = similarity(lastfm, pace)
        asking.history.http = httpx.AsyncClient(transport=httpx.MockTransport(note))
        started = anyio.current_time()
        async with anyio.create_task_group() as group:
            for _ in range(4):
                group.start_soon(asking.artists, SECRET, "Ana Brandt", 15)
        assert anyio.current_time() - started >= 0.5  # two at once, the others after
        assert seen == [ENDPOINT] * 4

    anyio.run(main)


def song(ident: str, isrc: str | None = None) -> CatalogTrack:
    return CatalogTrack(
        CatalogRef("demo", ident), f"Song {ident}", "Ana Brandt", 180_000, isrc=isrc
    )


def test_each_song_and_each_recording_once_and_never_the_seed() -> None:
    seed = song("1", "ZZSHJ9900001")
    listed = [
        song("2", "ZZSHJ9900002"),
        song("1"),  # the seed itself
        song("3", "zzshj9900001"),  # the seed's recording on another release
        song("2", "ZZSHJ9900002"),
        song("4", "ZZSHJ9900002"),  # that recording again
        song("5"),
        song("5"),
        song("6"),
    ]
    assert [t.ref.id for t in _distinct(listed, seed)] == ["2", "5", "6"]
    assert [t.ref.id for t in _distinct(listed)] == ["2", "1", "3", "5", "6"]
    # A library song as the seed: no catalog song, its recording by its ISRC.
    assert [t.ref.id for t in _distinct(listed, None, "zzshj9900002")] == ["1", "3", "5", "6"]


def test_lists_in_turn() -> None:
    assert _in_turn([[1, 2, 3], [], [10], [20, 21]]) == [1, 10, 20, 2, 21, 3]
    assert _in_turn([]) == [] and _in_turn([[], []]) == []


def test_song_radio_keeps_room_for_other_artists_when_combining_sources() -> None:
    seed = tuple(song(str(i)) for i in range(10))
    peers = tuple(replace(song(f"peer{i}"), artist=f"Trio {i // 2}") for i in range(48))
    assert _song_pool(seed + peers, "ANA BRANDT") == seed[:4] + peers[:46]
    # With places to spare, keep replacements in order for a caller who hid a song.
    assert _song_pool(seed + peers[:44], "Ana Brandt") == seed[:6] + peers[:44]


def test_radio_checks_all_credits_and_only_counts_visible_leads() -> None:
    picks = _Picks()
    picks.hidden = Hidden(
        artists=frozenset({"hidden"}), artist_names=frozenset({fold("Otto Vance")})
    )
    entry = {"artist": "Ana Brandt", "artistId": "a1"}
    # Artist and album radio have no limit on a lead artist.
    assert all(picks.accepts(entry) for _ in range(8))
    picks.seed_artist = fold("Another Artist")
    assert not picks.accepts({**entry, "albumArtists": [{"id": "hidden"}]})
    assert not picks.accepts({**entry, "artists": [{"id": "a1"}, {"id": "hidden"}]})
    assert not picks.accepts({**entry, "artist": "Ana Brandt feat. Otto Vance"})
    assert picks.accepts({**entry, "artists": [{"name": "Ana Brandt"}, {"name": "Guest"}]})
    assert picks.accepts({**entry, "artist": "ANA BRANDT feat. Guest"})
    assert not picks.accepts(entry)


def test_the_name_asked_of_lastfm() -> None:
    assert _lead("Ana Brandt feat. Otto Vance") == "Ana Brandt"
    assert _lead("Quill & Marrow") == "Quill & Marrow"  # a duo's name stays whole
    assert _somebody("Ana Brandt") and not _somebody("Various Artists")
    assert not _somebody("") and not _somebody(" - ")


def test_a_library_entry_s_first_artist() -> None:
    artists = [{"id": "a1", "name": "Ana Brandt"}, {"id": "a2", "name": "Otto Vance"}]
    entry = {"artist": "Ana Brandt & Otto Vance", "artists": artists}
    assert _first_named(entry) == "Ana Brandt"
    assert _first_named({"artist": "Ana Brandt"}) is None  # no list: the credit is read
    assert (
        _first_named({"artists": [{"name": " "}, "junk", {"name": "Otto Vance"}]}) == "Otto Vance"
    )


def test_navidrome_s_similar_artists_fill_up_the_list() -> None:
    ours = [{"id": "sh.ar.demo.1", "name": "Ilse Marek"}, {"id": "n2", "name": "Otto Vance"}]
    theirs = [
        {"id": "n2", "name": "Otto Vance"},  # in the list already, by ID
        {"id": "n3", "name": "ILSE MAREK"},  # ... by name
        {"id": "n4", "name": "Quill & Marrow"},
        {"id": "n5", "name": "Low Tide"},
    ]
    assert [e["id"] for e in _merged_artists(ours, theirs, 20)] == [
        "sh.ar.demo.1",
        "n2",
        "n4",
        "n5",
    ]
    assert [e["id"] for e in _merged_artists(ours, theirs, 3)] == ["sh.ar.demo.1", "n2", "n4"]
    assert [e["id"] for e in _merged_artists(ours, theirs, 1)] == ["sh.ar.demo.1"]
    assert _merged_artists([], theirs[2:], 5) == theirs[2:]


def test_navidrome_s_entries_of_artists_not_in_the_library_are_told_apart_by_name() -> None:
    ours = [{"id": "sh.ar.demo.1", "name": "Ilse Marek"}]
    theirs = [
        {"id": "-1", "name": "Quill & Marrow"},  # Navidrome's ID for one it does not have
        {"id": "-1", "name": "Low Tide"},
        {"id": "-1", "name": "ilse marek"},  # the listed one again
        {"id": "", "name": "Otto Vance"},
    ]
    names = [e["name"] for e in _merged_artists(ours, theirs, 20)]
    assert names == ["Ilse Marek", "Quill & Marrow", "Low Tide", "Otto Vance"]


def test_an_artist_navidrome_lists_too_keeps_navidrome_s_entry_for_the_caller() -> None:
    ours = [{"id": "n1", "name": "Ilse Marek"}, {"id": "sh.ar.demo.2", "name": "Low Tide"}]
    theirs = [
        {"id": "n3", "name": "Otto Vance"},
        {"id": "n1", "name": "Ilse Marek", "starred": "x"},
    ]
    merged = _merged_artists(ours, theirs, 20)
    assert merged[0] == {"id": "n1", "name": "Ilse Marek", "starred": "x"}
    assert [e["id"] for e in merged] == ["n1", "sh.ar.demo.2", "n3"]


def test_radio_s_catalog_requests_at_once_are_half_the_burst_and_five_at_most() -> None:
    """Half of what the catalog lets go at once (an add-on's burst), never more than
    ``MOST_LOOKUPS``: an add-on with a large burst may still answer only a few at once."""

    class Declared:
        def __init__(self, at_once: int | None) -> None:
            self.at_once = at_once

        async def requests_at_once(self) -> int | None:
            return self.at_once

    class Additions:
        clock = staticmethod(time.monotonic)

    radio = Radio(None, cast(CatalogAdditions, Additions()))

    async def main() -> None:
        for declared, total in ((1, 1), (4, 2), (10, 5), (11, 5), (20, 5), (1000, 5)):
            assert (await radio._slots(cast(Catalog, Declared(declared)))).total == total
        assert (await radio._slots(cast(Catalog, Declared(None)))).total == LOOKUPS
        assert MOST_LOOKUPS == 5

    anyio.run(main)


def test_a_busy_position_is_done_again_after_the_others_and_left_out_when_still_busy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A position the catalog turns away busy does not end the others: it is done again once
    they are done, and left out when still busy then; any other failure ends the rest."""
    from shijhon.views import radio as radio_module

    monkeypatch.setattr(radio_module, "LATER_SECONDS", 0.5)
    monkeypatch.setattr(radio_module, "LATER_PAUSE", 0.01)
    busy_left = {1: 1, 3: 10_000}  # position 1 busy once, position 3 always
    done: list[int] = []
    told: list[str] = []
    left_out: list[int] = []

    async def work(at: int) -> None:
        if busy_left.get(at, 0) > 0:
            busy_left[at] -= 1
            raise CatalogError("unavailable", "busy", busy=True)
        done.append(at)

    async def main() -> int:
        return await _each(5, work, busy=lambda: told.append("busy"), left_out=left_out.append)

    assert anyio.run(main) == 1
    assert sorted(done) == [0, 1, 2, 4] and done.index(1) > done.index(4)
    assert left_out == [3] and len(told) > 2

    async def failing(at: int) -> None:
        if at == 2:
            raise CatalogError("unavailable", "down")
        await anyio.lowlevel.checkpoint()

    async def ends() -> int:
        return await _each(4, failing)

    with pytest.raises(CatalogError, match="down"):
        anyio.run(ends)


def test_a_position_that_fails_for_its_request_is_left_out_and_never_asked_again() -> None:
    """A position the catalog does not answer in time, or answers with the add-on's error
    (``CatalogError.transient``), after another position was done does not end the others:
    it is left out at once, never asked again. The same failure before any position was
    done is the catalog's failure: it ends the rest."""
    failing = {1: 1, 3: 10_000}  # position 1 fails once, position 3 always
    tries: dict[int, int] = {}
    done: list[int] = []
    told: list[str] = []
    left_out: list[int] = []

    async def work(at: int) -> None:
        await anyio.sleep(0.01 * at)  # (position 0 is done first)
        tries[at] = tries.get(at, 0) + 1
        if failing.get(at, 0) > 0:
            failing[at] -= 1
            raise CatalogError("unavailable", "no answer in time", transient=True)
        done.append(at)

    async def main() -> int:
        return await _each(5, work, busy=lambda: told.append("busy"), left_out=left_out.append)

    assert anyio.run(main) == 2
    assert sorted(done) == [0, 2, 4] and left_out == [1, 3]
    assert tries == {0: 1, 1: 1, 2: 1, 3: 1, 4: 1} and len(told) == 2

    async def first_fails(at: int) -> None:
        if at == 0:
            raise CatalogError("unavailable", "add-on error (HTTP 502)", transient=True)
        await anyio.sleep(0.05)
        done.append(at)

    async def ends() -> int:
        return await _each(3, first_fails)

    done.clear()
    with pytest.raises(CatalogError, match="HTTP 502"):
        anyio.run(ends)
    assert done == []


@pytest.mark.parametrize(
    "limit",
    [
        CatalogError("rate_limited", "HTTP 429", retry_after=120.0),
        CatalogError("unavailable", "not ready yet", retry_after=60.0),
    ],
)
def test_a_rate_limit_ends_the_list_s_lookups_and_keeps_what_was_found(
    limit: CatalogError,
) -> None:
    """A rate limit (or a "not ready yet" longer than busy) after a position was done ends
    the positions still to do - left out, never asked again - keeps those done and is told
    to ``limited``; before any position was done it is raised."""
    asked: list[int] = []
    done: list[int] = []
    limited: list[CatalogError] = []
    left_out: list[int] = []
    slots = anyio.CapacityLimiter(1)  # (one at a time, in order)

    async def work(at: int) -> None:
        async with slots:
            asked.append(at)
            if at == 2:
                raise limit
            await anyio.lowlevel.checkpoint()
            done.append(at)

    async def main() -> int:
        return await _each(6, work, left_out=left_out.append, limited=limited.append)

    assert anyio.run(main) == 4
    # (The next may begin as the limit comes back; after a 429 the add-on's own pace
    # refuses it unasked: ``AddonCatalog._not_asked``.)
    assert done == [0, 1] and asked[:3] == [0, 1, 2] and len(asked) <= 4
    assert left_out == [2, 3, 4, 5]
    assert limited == [limit]

    async def first(at: int) -> None:
        raise limit

    async def ends() -> int:
        return await _each(3, first, limited=limited.append)

    with pytest.raises(CatalogError) as raised:
        anyio.run(ends)
    assert raised.value is limit and limited == [limit]


def test_radio_rests_from_the_catalog_as_long_as_it_said_to_wait() -> None:
    """After a rate limit: as long as its Retry-After, ``REST_SECONDS`` at least, and
    ``RATE_REST`` when it names no time; after another failure, ``REST_SECONDS``."""
    from shijhon.views.radio import RATE_REST, REST_SECONDS

    now = [100.0]

    class Additions:
        clock = staticmethod(lambda: now[0])

    radio = Radio(None, cast(CatalogAdditions, Additions()))
    assert radio._rest(CatalogError("rate_limited", "HTTP 429", retry_after=900.0)) == 900.0
    assert radio.resting_until == 1000.0 and radio._limited_now()
    assert radio._rest(CatalogError("rate_limited", "HTTP 429", retry_after=5.0)) == REST_SECONDS
    assert radio.resting_until == 1000.0  # (never shortened)
    now[0] = 2000.0
    assert not radio._limited_now()
    assert radio._rest(CatalogError("rate_limited", "HTTP 429")) == RATE_REST
    assert radio._rest(CatalogError("unavailable", "down")) == REST_SECONDS
    assert radio.resting_until == 2000.0 + RATE_REST


def test_a_busy_catalog_halves_radio_s_lookups_for_a_while() -> None:
    """Each busy answer (at most every ``SLOWER_AFTER`` seconds) halves radio's lookups at
    once, one at least; ``BUSY_CALM`` seconds with none bring them back."""
    from shijhon.views.radio import BUSY_CALM, SLOWER_AFTER

    class Declared:
        async def requests_at_once(self) -> int | None:
            return 10

    now = [100.0]

    class Additions:
        clock = staticmethod(lambda: now[0])

    radio = Radio(None, cast(CatalogAdditions, Additions()))
    catalog = cast(Catalog, Declared())

    async def main() -> None:
        assert (await radio._slots(catalog)).total == 5
        radio._slowed()
        assert (await radio._slots(catalog)).total == 2
        radio._slowed()  # (at once: not halved again)
        assert (await radio._slots(catalog)).total == 2
        now[0] += SLOWER_AFTER
        radio._slowed()
        assert (await radio._slots(catalog)).total == 1
        now[0] += SLOWER_AFTER
        radio._slowed()
        assert (await radio._slots(catalog)).total == 1
        now[0] += BUSY_CALM
        assert (await radio._slots(catalog)).total == 5
        assert radio._busy_total is None and radio._slowed_at > -math.inf

    anyio.run(main)

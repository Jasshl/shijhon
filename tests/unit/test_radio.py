"""Radio: what is asked of Last.fm and how its answers are read, the lists a radio is put
together from, and how a library artist's similar artists join Navidrome's."""

from __future__ import annotations

import json
from typing import Any, cast

import anyio
import httpx
import pytest
from aiolimiter import AsyncLimiter
from pydantic import SecretStr

from shijhon.catalog.model import CatalogRef, CatalogTrack
from shijhon.playlists import similar
from shijhon.playlists.history import ENDPOINT, History, RefusedKeys
from shijhon.playlists.similar import Similarity, SimilarUnavailable
from shijhon.views.radio import (
    _distinct,
    _first_named,
    _in_turn,
    _lead,
    _merged_artists,
    _somebody,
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
        b'{"similartracks": {"track": []}, "padding": "' + b"x" * similar.BODY_LIMIT + b'"}',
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

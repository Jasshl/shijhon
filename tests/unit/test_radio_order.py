"""Rules of a radio's list (``views/radio.py``): an artist's radio is the same list whatever
the catalog lets go at once and whatever order the artists' top songs come in, and a first
answer only ever its beginning; positions take their turns in order; a library song stands
for a catalog song only when the library's search was complete; varied picks are of the
same songs as the list's order; a list that failed partway is never taken as whole."""

from __future__ import annotations

import contextlib
import time
from types import SimpleNamespace
from typing import Any

import anyio
import pytest

from shijhon.catalog.editions import merge_twins
from shijhon.catalog.model import CatalogArtist, CatalogRef, CatalogTrack, Twins
from shijhon.delivery import pacing
from shijhon.views import radio as radio_module
from shijhon.views.radio import Radio, Seed, _InOrder, _List, _varied, _whole

ARTISTS = 16
SONGS = 4  # top songs of each


def ref(ident: str) -> CatalogRef:
    return CatalogRef("demo", ident)


class SlowTops:
    """A catalog whose artists' top songs come in the reverse order of the artists."""

    key = "demo"

    def __init__(self, at_once: int) -> None:
        self.at_once = at_once

    async def requests_at_once(self) -> int:
        return self.at_once

    async def top_songs(self, artist_id: str, limit: int = 10) -> tuple[CatalogTrack, ...]:
        await anyio.sleep(0.002 * (ARTISTS - int(artist_id[1:])))
        return tuple(
            CatalogTrack(ref(f"{artist_id}-{n}"), f"Song {n}", artist_id, 1000)
            for n in range(SONGS)
        )


def expected() -> list[str]:
    """The list as made before (two artists at a time, in order)."""
    tops = [[f"a{a}-{n}" for n in range(SONGS)] for a in range(ARTISTS)]
    lists: list[list[str]] = []
    whole: list[str] = []
    for start in range(0, ARTISTS, 2):
        for at in range(start, min(start + 2, ARTISTS)):
            most = radio_module.OWN_SONGS if at == 0 else radio_module.THEIR_SONGS
            lists.append(tops[at][:most])
        longest = max(len(items) for items in lists)
        whole = [items[i] for i in range(longest) for items in lists if i < len(items)]
        if len(whole) >= radio_module.RADIO_SONGS:
            break
    return whole[: radio_module.RADIO_SONGS]


@pytest.mark.anyio
@pytest.mark.parametrize("at_once", [2, 4, 8, 40])
async def test_an_artist_s_radio_is_the_same_whatever_the_catalog_lets_go_at_once(
    at_once: int,
) -> None:
    catalog: Any = SlowTops(at_once)
    radio = Radio(catalog, SimpleNamespace(clock=time.monotonic, discographies=None))  # type: ignore[arg-type]
    similar = tuple((f"a{a}", CatalogArtist(ref(f"a{a}"), f"a{a}")) for a in range(1, ARTISTS))

    async def similar_of(*_: Any) -> tuple[tuple[Any, ...], bool]:
        return similar, False

    radio._similar_of = similar_of  # type: ignore[method-assign]
    found: _List[CatalogTrack] = _List()
    seen: list[list[str]] = []
    changed = found.changed

    def noted() -> None:
        seen.append([t.ref.id for t in found.so_far()])
        changed()

    found.changed = noted  # type: ignore[method-assign]
    with pacing.urgent(found.urgency):  # (as a list is made: the turns' cap holds for it)
        await radio._artist_list(catalog, None, Seed("a0", ref("a0")), found)
    whole = [t.ref.id for t in found.so_far()]
    assert whole == expected()
    for shown in seen:  # what a request could have been answered with: its beginning
        assert shown == whole[: len(shown)]


def test_a_position_takes_its_turn_only_after_every_one_before_it() -> None:
    order = _InOrder(3)
    order.passed(1)  # (a later one found in the library at once)
    assert not order._gates[2].is_set() and not order._gates[1].is_set()
    order.passed(0)
    assert order._gates[1].is_set() and order._gates[2].is_set()
    assert not order._gates[3].is_set()
    order.passed(2)
    assert order._gates[3].is_set()


class Titles:
    """The library's songs found by a title: one linked song of the title, then others."""

    def __init__(self, found: int) -> None:
        self.found = found

    async def titled(self, query: str, *, alone: bool = False) -> list[dict[str, Any]]:
        songs = [{"id": "lib1", "title": "Common Title", "artist": "Someone", "duration": 200}]
        songs += [
            {"id": f"other{n}", "title": f"Other {n}", "artist": "Someone"}
            for n in range(self.found - 1)
        ]
        return songs

    def note(self, *_: Any) -> None:
        pass


@pytest.mark.anyio
@pytest.mark.parametrize("found", [49, 50])
async def test_a_library_song_stands_for_its_catalog_song_only_from_a_whole_search(
    found: int,
) -> None:
    """The library's one song of a title, linked to a catalog song, is that song without a
    catalog search - unless the library's search was a full page (another song of the title
    may be past it): then the catalog's search says which it is."""
    additions = SimpleNamespace(
        clock=time.monotonic, discographies=None, library_songs=Titles(found)
    )
    catalog: Any = SimpleNamespace(key="demo")
    radio = Radio(catalog, additions)  # type: ignore[arg-type]
    searched: list[str] = []

    async def linked(song: str) -> CatalogRef | None:
        return ref("cat1") if song == "lib1" else None

    async def search(_: Any, artist: str, title: str) -> CatalogTrack:
        searched.append(title)
        return CatalogTrack(ref("cat2"), title, artist, 200_000)

    radio._linked = linked  # type: ignore[method-assign]
    radio._song = search  # type: ignore[method-assign]
    turn: Any = contextlib.nullcontext()
    track = await radio._listed(catalog, {"someone": "ar1"}, turn, "Someone", "Common Title")
    assert track is not None
    if found < radio_module.CANDIDATES:
        assert track.ref == ref("cat1") and searched == []
    else:
        assert track.ref == ref("cat2") and searched == ["Common Title"]


def test_varied_picks_are_of_the_same_songs_as_the_list_s_order() -> None:
    """Clean and explicit twins are one song before the picks: the whole list picked at
    random holds the same recordings as the list's order, whichever twin comes first."""
    a = CatalogTrack(ref("t1"), "Twin Song", "Someone", 200_000)
    b = CatalogTrack(ref("t2"), "Twin Song", "Someone", 200_000)
    others = [CatalogTrack(ref(f"s{n}"), f"Song {n}", "Someone", 180_000) for n in range(8)]
    songs = (a, *others, b)
    ordered = {t.ref for t in merge_twins(songs, Twins.EXPLICIT)}
    for _ in range(50):
        picked = _varied(songs, 50, Twins.EXPLICIT)
        assert {t.ref for t in picked} == ordered and len(picked) == len(ordered)


def test_a_list_that_failed_partway_is_never_taken_as_whole() -> None:
    assert _whole("saved") and _whole("saved (refreshing)") and _whole("asked")
    assert not _whole("failed (2 known so far)") and not _whole("first page (5 known so far)")
    assert not _whole("timed out (3 known so far)")


class SlowSongs:
    """A catalog whose song lookups take a moment: counts how many go at once."""

    key = "demo"

    def __init__(self) -> None:
        self.now = 0
        self.most = 0

    async def requests_at_once(self) -> int:
        return 2  # (the radios' turns: one at a time)

    async def song(self, song_id: str) -> CatalogTrack:
        self.now += 1
        self.most = max(self.most, self.now)
        await anyio.sleep(0.02)
        self.now -= 1
        return CatalogTrack(ref(song_id), "A Song", "Someone", 1000, artists=("Someone",))


@pytest.mark.anyio
async def test_a_radio_s_seed_lookups_take_the_radios_turns() -> None:
    """Seeds looked up at once (several radios' first requests) take a radio's turn each,
    as a list's lookups do: never more at once than the radios' turns."""
    catalog: Any = SlowSongs()
    radio = Radio(catalog, SimpleNamespace(clock=time.monotonic, discographies=None))  # type: ignore[arg-type]
    with pacing.urgent(pacing.Urgency(pacing.RADIO, yields=True)):
        async with anyio.create_task_group() as tg:
            for n in range(4):
                seed = Seed("Someone", song=ref(f"s{n}"))
                tg.start_soon(radio._full, catalog, seed)
    assert catalog.most == 1

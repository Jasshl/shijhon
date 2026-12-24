"""Search and artist-page additions: query handling and de-duplication against the library
(with the edition rules)."""

from __future__ import annotations

import dataclasses
from typing import Any
from urllib.parse import urlencode

import anyio
import pytest

from shijhon.catalog.base import CatalogError, SearchResults
from shijhon.catalog.editions import LibraryAlbum, dedupe_editions, held_by_library, merge_twins
from shijhon.catalog.model import (
    CatalogArtist,
    CatalogRef,
    CatalogRelease,
    CatalogTrack,
    ReleaseKind,
    Twins,
)
from shijhon.proxy.params import RestCall
from shijhon.views.additions import (
    CatalogAdditions,
    _count,
    _term,
    _wanted,
    as_library,
    excluding,
    library_album,
)


def release(
    ref: str, title: str, date: str, tracks: int, kind: ReleaseKind = ReleaseKind.ALBUM
) -> CatalogRelease:
    return CatalogRelease(
        CatalogRef("demo", ref), title, "Mara Vance", kind, date, track_count=tracks
    )


def cards(releases: list[CatalogRelease], *library: LibraryAlbum) -> list[str]:
    return [r.ref.id for r in dedupe_editions(releases, library)]


def call(query: str) -> RestCall:
    return RestCall.build("search3", "GET", b"/rest/search3", query.encode(), [], None)


def test_search_terms() -> None:
    assert _term("  Salt   Harbor ") == "salt harbor"
    assert _term('""') == _term("") == ""
    assert _term('"quoted"') == "quoted"


def test_requested_counts_and_first_pages() -> None:
    assert _wanted(call("query=x")) == {"artist": 20, "album": 20, "song": 20}
    assert _wanted(call("query=x&albumOffset=20&songCount=0")) == {"artist": 20}
    assert _wanted(call("query=x&songCount=5000")) == {}  # a sync, not a search
    assert _wanted(call("query=x&albumCount=many")) == {"artist": 20, "album": 20, "song": 20}


def test_a_library_album_hides_its_card_whatever_its_year_and_size() -> None:
    """Owned tags and the catalog often disagree on years; a partly owned album is still
    that album."""
    catalog = [release("std", "Salt Harbor", "1984-05-01", 12)]
    owned = LibraryAlbum("Salt Harbor", "Mara Vance", 1986, 3)
    assert cards(catalog, owned) == []
    # A self-titled series: the library album covers the album of its year (or the latest
    # earlier one), not the others.
    series = [
        release("s1", "Mara Vance", "2001-05-01", 10),
        release("s2", "Mara Vance", "2004-05-01", 11),
    ]
    assert cards(series, LibraryAlbum("Mara Vance", "Mara Vance", 2005, 11)) == ["s1"]


def test_much_larger_editions_stay_next_to_a_library_album() -> None:
    catalog = [
        release("std", "Salt Harbor", "1984-05-01", 12),
        release("big", "Salt Harbor (Super Deluxe Edition)", "1984-05-01", 40),
    ]
    assert cards(catalog, LibraryAlbum("Salt Harbor", "Mara Vance", 1984, 5)) == ["big"]
    # The library has the super deluxe: the standard edition still shows.
    owned = LibraryAlbum("Salt Harbor (Super Deluxe Edition)", "Mara Vance", 1984, 40)
    assert cards(catalog, owned) == ["std"]


def test_a_partly_owned_edition_never_sets_a_card_s_size() -> None:
    """The library may hold only some tracks of an edition."""
    remaster = [release("rm", "X (Remastered)", "1990-05-01", 12)]
    assert cards(remaster, LibraryAlbum("X", "Mara Vance", 1990, 3)) == []
    deluxe = [
        release("dx", "X (Deluxe Edition)", "1990-05-01", 18),
        release("sd", "X (Super Deluxe Edition)", "1990-05-01", 40),
    ]
    assert cards(deluxe, LibraryAlbum("X (Deluxe Edition)", "Mara Vance", 1990, 5)) == ["sd"]
    both = [release("std", "X", "1990-05-01", 12), deluxe[1]]
    owned = LibraryAlbum("X (Super Deluxe Edition)", "Mara Vance", 1990, 15)
    assert cards(both, owned) == ["std"]


def test_release_types_count_only_when_known() -> None:
    single = [release("sg", "Salt Harbor - Single", "1984-05-01", 1, ReleaseKind.SINGLE)]
    assert cards(single, LibraryAlbum("Salt Harbor", "Mara Vance")) == []
    assert cards(single, LibraryAlbum("Salt Harbor", "Mara Vance", kind=ReleaseKind.ALBUM)) == [
        "sg"
    ]
    # Albums and compilations are the same kind of card.
    soundtrack = [release("st", "Film", "2001-05-01", 20, ReleaseKind.COMPILATION)]
    assert cards(soundtrack, LibraryAlbum("Film", "Mara Vance", kind=ReleaseKind.ALBUM)) == []


def test_other_artists_and_titles_are_not_hidden() -> None:
    catalog = [release("std", "Salt Harbor", "1984-05-01", 12)]
    assert cards(catalog, LibraryAlbum("Salt Harbor", "Somebody Else")) == ["std"]
    assert cards(catalog, LibraryAlbum("Salt Harbor (Live)", "Mara Vance")) == ["std"]
    assert cards(catalog, LibraryAlbum("Salt Harbor", "Mara Vance & Guest")) == []


def test_navidrome_album_entries() -> None:
    entry = {"name": "A", "artist": "B", "year": 1999, "songCount": 7, "releaseTypes": ["EP"]}
    assert library_album(entry) == LibraryAlbum("A", "B", 1999, 7, ReleaseKind.EP)
    plain = {"name": "A", "artist": "B", "year": 0, "songCount": 7, "releaseTypes": []}
    assert library_album(plain).kind is None and library_album(plain).year is None
    assert library_album({**plain, "isCompilation": True}).kind == ReleaseKind.COMPILATION


class Stub:
    """A catalog with one artist of the searched name."""

    key = "demo"
    region = "xx"

    def __init__(self, *, delay: float = 0.0, error: str | None = None) -> None:
        self.delay, self.error = delay, error
        self.searches: list[str] = []

    async def search(self, term: str, limit: int = 20) -> SearchResults:
        self.searches.append(term)
        await anyio.sleep(self.delay)
        if self.error:
            raise CatalogError(self.error, "test")
        return SearchResults(artists=(CatalogArtist(CatalogRef("demo", "1"), term.upper()),))

    async def artist_releases(self, artist_id: str) -> tuple[CatalogRelease, ...]:
        return (release("r1", "Some Album", "2001-01-01", 10),)


def additions(stub: Stub, **kwargs: Any) -> CatalogAdditions:
    return CatalogAdditions(stub, None, None, **kwargs)  # type: ignore[arg-type]


@pytest.mark.anyio
async def test_short_artist_names_get_artist_page_additions() -> None:
    stub = Stub()
    found = await additions(stub)._discography(stub, "Xo", [])  # type: ignore[arg-type]
    assert [r.ref.id for r in found] == ["r1"]
    assert await additions(stub)._discography(stub, "Various Artists", []) == ()  # type: ignore[arg-type]


@pytest.mark.anyio
async def test_catalog_lookups_are_shared_bounded_and_rest_after_failures() -> None:
    stub = Stub(delay=0.2)
    shared = additions(stub, budget_seconds=1.0)

    async def look(key: str) -> Any:
        return await shared._within_budget(key, lambda: stub.search(key))

    async with anyio.create_task_group() as tg:
        for _ in range(3):
            tg.start_soon(look, "same")
    assert stub.searches == ["same"]  # one lookup for three requests
    failing = Stub(error="unavailable")
    resting = additions(failing, rest_seconds=60.0)
    assert await resting._within_budget("a", lambda: failing.search("a")) == (None, "failed")
    assert await resting._within_budget("b", lambda: failing.search("b")) == (
        None,
        "skipped: resting after a failure",
    )
    assert failing.searches == ["a"]  # resting after the failure


@pytest.mark.anyio
@pytest.mark.parametrize(("named", "rests"), [(120.0, 120.0), (5.0, 60.0), (None, 300.0)])
async def test_a_rate_limit_rests_every_lookup_for_its_retry_after(
    named: float | None, rests: float
) -> None:
    """The catalog limiting requests: lookups for additions - song-only searches' too - rest
    for its Retry-After, a minute at least (five without one), and say why."""
    now = [1000.0]
    stub = Stub()
    shared = additions(stub, rest_seconds=30.0, clock=lambda: now[0])

    async def limited() -> Any:
        raise CatalogError("rate_limited", "HTTP 429", retry_after=named)

    found = await shared._within_budget("a", limited, songs_only=True)
    assert found == (None, "rate limited")
    assert shared.resting_until == 1000.0 + rests
    now[0] += rests - 1
    assert await shared._within_budget("b", lambda: stub.search("b")) == (
        None,
        "skipped: the catalog is rate limited",
    )
    now[0] += 1
    assert (await shared._within_budget("c", lambda: stub.search("c")))[1] == "asked"
    assert stub.searches == ["c"]


def test_a_count_is_read_as_navidrome_reads_it() -> None:
    """Go's ParseInt, base 10, 64 bits - anything else is the
    default (Python's int() also takes spaces, underscores and other scripts' digits)."""
    assert [_count(text, 50) for text in ("5", "+7", "-1", "007")] == [5, 7, -1, 7]
    assert _count(str(2**63 - 1), 50) == 2**63 - 1 and _count(str(-(2**63)), 50) == -(2**63)
    for text in (None, "", " 1 ", "1_0", "1.0", "ten", "0x10", "\u0663", str(2**63)):
        assert _count(text, 50) == 50, text
    # However long: zeros before a number are read, digits past 64 bits are not.
    assert _count("0" * 5000 + "12", 50) == 12 and _count("-" + "0" * 5000, 50) == 0
    assert _count("9" * 5000, 50) == 50 and _count("-" + "9" * 5000, 50) == 50


class Naming:
    """Navidrome, as the service account: an artist by its ID, after a while."""

    def __init__(self, delay: float) -> None:
        self.delay, self.calls = delay, 0

    async def subsonic(self, method: str, params: list[tuple[str, str]]) -> dict[str, Any]:
        assert method == "getArtist"
        self.calls += 1
        await anyio.sleep(self.delay)
        return {"artist": {"id": dict(params)["id"], "name": "A Guest"}}


@pytest.mark.anyio
async def test_a_library_artists_name_is_looked_up_once_and_within_the_budget() -> None:
    """``getTopSongs`` by a library artist's own ID. The artist's name
    is looked up within the request's one budget - when that ends, Navidrome's own answer
    (None: forwarded) - and requests at the same time share one lookup, remembered."""
    slow = Naming(delay=1.0)
    views = CatalogAdditions(
        Stub(),  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        navidrome=slow,  # type: ignore[arg-type]
        budget_seconds=0.1,
    )

    class Caller:
        async def caller(self) -> Any:
            return dataclasses.make_dataclass("Who", ["username"])("someone")

    asked = RestCall.build(
        "getTopSongs", "GET", b"/rest/getTopSongs", b"id=guest-1&f=json&c=t", [], None
    )
    started = anyio.current_time()
    assert await views.top_songs(asked, Caller()) is None  # type: ignore[arg-type]
    assert anyio.current_time() - started < 0.6  # (its budget, not the lookup's second)
    quick = Naming(delay=0.05)
    views.navidrome = quick  # type: ignore[assignment]
    names: list[str | None] = []

    async def look() -> None:
        names.append(await views._library_name("guest-1"))

    async with anyio.create_task_group() as group:
        for _ in range(5):
            group.start_soon(look)
    assert names == ["A Guest"] * 5 and quick.calls == 1
    assert await views._library_name("guest-1") == "A Guest" and quick.calls == 1  # remembered
    assert await views._library_name("guest-2") == "A Guest" and quick.calls == 2


def song(ident: str, title: str, artist: str, ms: int, **flags: bool) -> CatalogTrack:
    return CatalogTrack(CatalogRef("x", ident), title, artist, ms, **flags)


@pytest.mark.anyio
async def test_search_checks_each_library_copy_of_the_recording_title() -> None:
    views = additions(Stub())

    async def unlinked(refs: list[str]) -> dict[str, tuple[str, ...]]:
        return {}

    views._linked = unlinked  # type: ignore[method-assign]
    track = song("a", "Open Door (Remastered)", "Mara Vance", 201_900)
    live = song("b", "Open Door (Live)", "Mara Vance", 201_900)
    own = {"title": "Open Door", "artist": "Mara Vance feat. Guest", "duration": 201}
    others = [{**own, "duration": 196}, {**own, "artist": "Somebody Else"}]
    assert await views._missing_songs([track, live, track], others) == [track, live]
    assert await views._missing_songs([track, live], [*others, own]) == [live]
    assert await views._missing_songs([track, live], [own, *others]) == [live]


def test_songs_without_flags_merge_on_title_artist_and_length() -> None:
    """A catalog that does not flag clean and explicit versions."""
    tracks = [
        song("1", "Open Door", "Mara Vance", 200_000),
        song("2", "Open Door", "Mara Vance feat. Guest", 201_500),  # within 2 s
        song("3", "Open Door", "Mara Vance", 205_000),  # another length
        song("4", "Open Door (Live)", "Mara Vance", 200_000),
        song("5", "Open Door", "Somebody Else", 200_000),
    ]
    assert [t.ref.id for t in merge_twins(tracks, Twins.EXPLICIT)] == ["1", "3", "4", "5"]


def test_clean_and_explicit_songs_follow_the_setting() -> None:
    twins = [
        song("c", "Open Door", "Mara Vance", 200_000, clean=True),
        song("e", "Open Door", "Mara Vance", 200_400, explicit=True),
    ]
    assert [t.ref.id for t in merge_twins(twins, Twins.EXPLICIT)] == ["e"]
    assert [t.ref.id for t in merge_twins(twins, Twins.CLEAN)] == ["c"]
    assert [t.ref.id for t in merge_twins(twins, Twins.BOTH)] == ["c", "e"]


def test_clean_and_explicit_albums_follow_the_setting() -> None:
    explicit = dataclasses.replace(release("e", "Open Door", "2020-01-01", 10), explicit=True)
    clean = dataclasses.replace(release("c", "Open Door", "2020-01-01", 10), clean=True)
    assert dedupe_editions([clean, explicit]) == [explicit]
    assert dedupe_editions([clean, explicit], twins=Twins.CLEAN) == [clean]
    assert dedupe_editions([clean, explicit], twins=Twins.BOTH) == [clean, explicit]
    # With both, a library album hides only the card of its own kind.
    owned = LibraryAlbum("Open Door", explicit.artist, 2020, clean=True)
    assert dedupe_editions([clean, explicit], [owned], twins=Twins.BOTH) == [explicit]
    assert dedupe_editions([clean, explicit], [owned]) == []


def test_look_alikes_that_are_not_twins_stay() -> None:
    """With flags, only a clean song and one that is not clean are twins; other suffixes
    name other recordings."""
    tracks = [
        song("e", "Open Door", "Mara Vance", 200_000, explicit=True),
        song("k", "Open Door (Karaoke Version)", "Mara Vance", 200_300),
        song("c", "Open Door", "Mara Vance", 200_100, clean=True),
        song("e2", "Open Door", "Mara Vance", 200_000, explicit=True),  # another release
    ]
    assert [t.ref.id for t in merge_twins(tracks, Twins.EXPLICIT)] == ["e", "k", "e2"]


@pytest.mark.anyio
@pytest.mark.parametrize("twins", [Twins.EXPLICIT, Twins.BOTH])
async def test_hidden_library_songs_stand_once_per_song_and_per_recording(twins: Twins) -> None:
    """Catalog songs linked to library songs the caller's selection hides
    stand for them once - one entry per library song and per recording (ISRC) -, and
    clean/explicit twins among them follow the twins setting, as other catalog songs do."""
    door = CatalogTrack(CatalogRef("demo", "a"), "Open Door", "Mara Vance", 200_000, isrc="ZZ01")
    again = dataclasses.replace(door, ref=CatalogRef("demo", "b"))  # another release's copy
    isrc = dataclasses.replace(door, ref=CatalogRef("demo", "c"))  # the recording elsewhere
    clean = CatalogTrack(CatalogRef("demo", "d"), "Night Song", "Mara Vance", 180_000,
                         isrc="ZZ02", clean=True)  # fmt: skip
    explicit = dataclasses.replace(clean, ref=CatalogRef("demo", "e"), isrc="ZZ03", clean=False,
                                   explicit=True)  # fmt: skip
    linked = {"demo:a": ("n1",), "demo:b": ("n1",), "demo:c": ("n2",), "demo:d": ("n3",),
              "demo:e": ("n4",)}  # fmt: skip
    views = additions(Stub(), twins=twins)

    async def links(refs: list[str]) -> dict[str, tuple[str, ...]]:
        return {ref: linked[ref] for ref in refs if ref in linked}

    async def shown(kind: str, idents: Any) -> frozenset[str]:
        return frozenset()  # the selection shows none of them

    views._linked = links  # type: ignore[method-assign]
    found = await views._missing_songs([door, again, isrc, clean, explicit], [], shown)
    expected = ["a", "d", "e"] if twins is Twins.BOTH else ["a", "e"]
    assert sorted(t.ref.id for t in found) == expected


@pytest.mark.parametrize("value", [" 10", "1_0", "\u0663", str(2**63), "9" * 5000])
def test_search_counts_use_navidrome_defaults_for_unreadable_numbers(value: str) -> None:
    assert _wanted(call(urlencode({"albumCount": value, "songCount": "0"}))) == {
        "artist": 20,
        "album": 20,
    }
    assert _wanted(call(urlencode({"albumOffset": value, "songCount": "0"}))) == {
        "artist": 20,
        "album": 20,
    }


def test_an_album_not_completed_by_choice_excludes_every_edition_of_its_name() -> None:
    """Apps never show two albums of one name: every catalog release of the name and artist
    of an album an administrator chose not to complete goes before edition rules apply -
    several of one year with other sizes, clean and explicit ones - while another name, or
    another artist's album of that name, stays."""
    standard = release("a", "Harbor Lights", "2010-01-01", 9)
    shorter = release("b", "Harbor Lights", "2010-01-01", 5)
    clean = dataclasses.replace(release("c", "Harbor Lights", "2010-01-01", 9), clean=True)
    deluxe = release("d", "Harbor Lights (Deluxe Edition)", "2010-01-01", 30)
    other = dataclasses.replace(release("e", "Harbor Lights", "2010-01-01", 9), artist="Ida Noor")
    found = [standard, shorter, clean, deluxe, other]
    left = LibraryAlbum("harbor  lights", "Mara Vance feat. Oli Brandt", 2010)
    assert excluding(found, [left]) == [deluxe, other]
    # An owned clean edition (Navidrome names it "... (Clean)") excludes the same releases.
    assert excluding(found, [LibraryAlbum("Harbor Lights (Clean)", "Mara Vance")]) == [
        deluxe,
        other,
    ]
    assert excluding(found, []) == found
    # Without the exclusion, the edition rules would keep the shorter edition's card.
    kept = dedupe_editions(found[:3], [LibraryAlbum("Harbor Lights", "Mara Vance", 2010)])
    assert kept


def test_the_releases_held_by_library_albums_are_those_of_their_cards() -> None:
    """``held_by_library``: the releases ``dedupe_editions`` leaves out for a library album -
    its card's editions, not the cards of other years or another album, nor a card left out
    for another edition of the catalog's own."""
    first = release("a", "Harbor Lights", "2010-01-01", 9)
    clean = dataclasses.replace(release("b", "Harbor Lights", "2010-01-01", 9), clean=True)
    later = release("c", "Harbor Lights", "2024-01-01", 12)
    other = release("d", "Night Tides", "2010-01-01", 10)
    found = [first, clean, later, other]
    owned = LibraryAlbum("Harbor Lights", "Mara Vance", 2010)
    assert held_by_library(found, [owned]) == [first, clean]
    assert cards(found, owned) == ["c", "d"]
    # The release an album is shown complete from holds its own card too.
    assert held_by_library(found, [owned, as_library(later)]) == [first, clean, later]
    assert held_by_library(found, []) == []
    # Clean editions on cards of their own ("both"): only a clean library album holds one.
    assert held_by_library(found, [owned], twins=Twins.BOTH) == [first]


@pytest.mark.anyio
async def test_a_song_s_album_hidden_beside_an_owned_album_takes_the_song_along() -> None:
    """A search's catalog songs whose album an owned album of the answer hides go - the
    album known from the search's albums or only from what the song says of it (a song-only
    search) -, but the songs of the release the album is shown complete from (its own
    missing songs), songs linked to a library song and songs of other albums stay."""
    owned = LibraryAlbum("Harbor Lights", "Mara Vance", 2010)

    def track(ident: str, album: str, title: str, date: str) -> CatalogTrack:
        return CatalogTrack(
            CatalogRef("demo", ident), f"Song {ident}", "Mara Vance", 200_000,
            album=CatalogRef("demo", album), album_title=title, release_date=date,
        )  # fmt: skip

    old = track("1", "a", "Harbor Lights", "2010-01-01")  # the edition of the owned year
    new = track("2", "c", "Harbor Lights", "2024-01-01")  # the release it is completed from
    linked = track("3", "a", "Harbor Lights", "2010-01-01")
    elsewhere = track("4", "d", "Night Tides", "2010-01-01")
    views = additions(Stub())
    states: dict[str, str] = {"o1": "demo:c"}

    async def completing(albums: Any, refs: Any) -> dict[str, str]:
        albums, refs = set(albums), set(refs)
        return {a: r for a, r in states.items() if a in albums or r in refs}

    async def links(refs: list[str]) -> dict[str, tuple[str, ...]]:
        return {"demo:3": ("n3",)} if "demo:3" in refs else {}

    views.completing = completing
    views._linked = links  # type: ignore[method-assign]
    songs = [old, new, linked, elsewhere]
    for albums in ((), (release("a", "Harbor Lights", "2010-01-01", 9),)):
        found = SearchResults(albums=albums, songs=tuple(songs))
        hidden = await views._hidden_albums(found, [("o1", owned)], set())
        assert hidden == {"demo:a"}
        kept = await views._missing_songs(songs, [], hidden_albums=hidden)
        assert [t.ref.id for t in kept] == ["2", "4"]
    # Not completed by choice: every album of its name goes, and its songs with it.
    states.clear()
    found = SearchResults(songs=tuple(songs))
    hidden = await views._hidden_albums(found, [("o1", owned)], {"o1"})
    assert hidden == {"demo:a", "demo:c"}
    # Neither: nothing goes, and nothing is asked without owned albums.
    assert await views._hidden_albums(found, [("o1", owned)], set()) == set()
    assert await views._hidden_albums(found, [], set()) == set()


@pytest.mark.anyio
async def test_a_release_an_owned_album_has_every_song_of_stands_for_it_once() -> None:
    """An owned single matched to "Song (feat. B) - Single" (a ``complete`` match, as
    ``completing`` gives it): its card goes while the caller's selection shows the owned
    album; while it hides it, the card stands for it once. A remix single of the title
    keeps its card either way."""
    owned = LibraryAlbum("Harbor Lights", "Mara Vance", 2021, 1)
    feat = release("f", "Harbor Lights (feat. Ostin Vale) - Single", "2021-04-02", 1,
                   ReleaseKind.SINGLE)  # fmt: skip
    remix = release("x", "Harbor Lights (Night Remix) - Single", "2021-06-01", 1,
                    ReleaseKind.SINGLE)  # fmt: skip
    views = additions(Stub())
    visible: set[str] = {"o1"}

    async def completing(albums: Any, refs: Any) -> dict[str, str]:
        return {"o1": "demo:f"} if "demo:f" in set(refs) else {}

    async def committed(refs: list[str]) -> dict[str, tuple[str, ...]]:
        return {}

    async def shown(kind: str, idents: Any) -> frozenset[str]:
        return frozenset(set(idents) & visible)

    views.completing = completing
    views._committed = committed  # type: ignore[method-assign]
    # Without the match the guest's card stays (a single keeps its name).
    assert [r.ref.id for r in dedupe_editions([feat, remix], [owned])] == ["f", "x"]
    found = await views._missing_releases([feat, remix], [owned], shown)
    assert [r.ref.id for r in found] == ["x"]
    visible.clear()  # the selection hides the owned single
    found = await views._missing_releases([feat, remix], [owned], shown)
    assert [r.ref.id for r in found] == ["f", "x"]

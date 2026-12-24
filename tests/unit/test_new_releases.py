"""New releases of followed artists (``new_releases.py``): who is followed, what a check
asks and saves, and what stays when it cannot finish - with stand-ins for Navidrome and
the catalog (the newest list itself: ``test_G_new_releases``)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from shijhon import new_releases
from shijhon.catalog.base import CatalogError, SearchResults
from shijhon.catalog.model import CatalogArtist, CatalogRef, CatalogRelease, ReleaseKind
from shijhon.navidrome.client import NavidromeError
from shijhon.new_releases import (
    CHECK_SECONDS,
    RETRY_SECONDS,
    NewReleases,
    NotSignedIn,
    Read,
    Unavailable,
    check_order,
    people,
    released,
)
from shijhon.store import Store
from shijhon.taste import Steering, TasteProfiles
from shijhon.views.additions import CatalogAdditions
from shijhon.views.discographies import Discographies

pytestmark = pytest.mark.anyio

TODAY = date(2031, 5, 20)
NOW = datetime(2031, 5, 20, 12, tzinfo=UTC).timestamp()


def release(ident: str, title: str, artist: str, day: str, tracks: int = 10) -> CatalogRelease:
    return CatalogRelease(
        CatalogRef("test", ident), title, artist, ReleaseKind.ALBUM, day, track_count=tracks
    )


class Catalog:
    """Artists by name, each with releases; counts what it is asked."""

    key = "test"
    region = ""

    def __init__(self) -> None:
        self.releases: dict[str, list[CatalogRelease]] = {}
        self.searches: list[str] = []
        self.lists: list[str] = []
        self.failing: CatalogError | None = None

    def add(self, name: str, *releases: CatalogRelease) -> None:
        self.releases[name] = list(releases)

    async def search(self, term: str, limit: int = 20) -> SearchResults:
        if self.failing is not None:
            raise self.failing
        self.searches.append(term)
        found = [n for n in self.releases if n.lower() == term.lower()]
        return SearchResults(
            artists=tuple(
                CatalogArtist(CatalogRef("test", f"a.{n}".replace(" ", "")), n) for n in found
            )
        )

    async def artist_releases(self, artist_id: str) -> tuple[CatalogRelease, ...]:
        if self.failing is not None:
            raise self.failing
        self.lists.append(artist_id)
        name = next(n for n in self.releases if f"a.{n}".replace(" ", "") == artist_id)
        return tuple(self.releases[name])


class Navidrome:
    """The service account's view: each artist's albums in the library."""

    library_id = 1

    def __init__(self) -> None:
        self.albums: dict[str, list[dict[str, Any]]] = {}
        self.down = False

    async def subsonic(self, method: str, params: Sequence[tuple[str, str]] = ()) -> dict[str, Any]:
        assert method == "getArtist"
        if self.down:
            raise NavidromeError("getArtist: ConnectError")
        ident = dict(params)["id"]
        if ident not in self.albums:
            raise NavidromeError("getArtist: Artist not found", 70)
        return {"artist": {"id": ident, "album": self.albums[ident]}}


class Account:
    """One account's favorites, recently played albums and ratings, as Navidrome answers
    it."""

    def __init__(self) -> None:
        self.starred: dict[str, list[dict[str, Any]]] = {}
        self.recent: list[dict[str, Any]] = []
        self.artists: list[dict[str, Any]] = []  # getArtists (with their ratings)
        self.rated_albums: list[dict[str, Any]] = []
        self.songs: list[dict[str, Any]] = []  # every song (search3 with an empty query)
        self.calls: list[str] = []
        self.refused = False
        self.down = False

    async def reader(self) -> Read:
        if self.refused:
            raise NotSignedIn
        if self.down:
            raise Unavailable

        async def read(method: str, params: Sequence[tuple[str, str]]) -> dict[str, Any]:
            self.calls.append(method)
            given = dict(params)
            if method == "getStarred2":
                return {"starred2": self.starred}
            if method == "getArtists":
                return {"artists": {"index": [{"name": "#", "artist": self.artists}]}}
            if method == "search3":
                assert given["query"] == ""
                start, size = int(given["songOffset"]), int(given["songCount"])
                return {"searchResult3": {"song": self.songs[start : start + size]}}
            assert method == "getAlbumList2"
            if given["type"] == "highest":
                start = int(given.get("offset", "0"))
                return {"albumList2": {"album": self.rated_albums[start : start + 500]}}
            assert given["type"] == "recent"
            return {"albumList2": {"album": self.recent}}

        return read


class World:
    def __init__(self, store: Store) -> None:
        self.store = store
        self.catalog = Catalog()
        self.navidrome = Navidrome()
        self.accounts: dict[str, Account] = {}
        self.now = NOW
        self.today = TODAY
        additions = CatalogAdditions(self.catalog, store, None)  # type: ignore[arg-type]
        self.steering = Steering(store, clock=lambda: self.now)
        self.taste = TasteProfiles(store, self.steering, "1", clock=lambda: self.now)
        self.releases = NewReleases(
            store,
            self.navidrome,  # type: ignore[arg-type]
            self.catalog,  # type: ignore[arg-type]
            additions,
            Discographies(store, max_age_seconds=7 * 86400, clock=lambda: self.now),
            lambda owner: self.accounts[owner].reader(),
            taste=self.taste,
            clock=lambda: self.now,
            today=lambda: self.today,
        )

    def account(self, owner: str) -> Account:
        return self.accounts.setdefault(owner, Account())

    def artist(self, ident: str, name: str, *albums: str) -> dict[str, str]:
        """An artist of the library, with the albums it has of them."""
        self.navidrome.albums[ident] = [
            {"id": f"{ident}.{n}", "name": title, "artist": name} for n, title in enumerate(albums)
        ]
        return {"id": ident, "name": name}

    def later(self, seconds: float) -> None:
        self.now += seconds
        self.today = datetime.fromtimestamp(self.now, UTC).date()

    async def titles(self, owner: str) -> list[str]:
        return [r.title for r in await self.releases.releases(owner)]

    async def row(self, owner: str) -> dict[str, Any]:
        found = await self.store.fetchone(
            "SELECT * FROM new_release_accounts WHERE owner_id = ?", [owner]
        )
        assert found is not None
        return dict(found)


@pytest.fixture
async def world(tmp_path: Path) -> Any:
    opened = await Store.open(tmp_path / "shijhon.sqlite3")
    try:
        yield World(opened)
    finally:
        await opened.close()


def days_ago(days: int) -> str:
    return (TODAY - timedelta(days=days)).isoformat()


def played(days: int) -> str:
    return datetime.fromtimestamp(NOW - days * 86400, UTC).isoformat().replace("+00:00", "Z")


def test_a_date_needs_a_month_to_be_a_day() -> None:
    assert released("2031-05-18") == date(2031, 5, 18)
    assert released("2031-05") == date(2031, 5, 1)
    assert released("2031") is None  # a year alone is never new
    assert released("2031-02-30") is None and released(None) is None and released("soon") is None


def test_the_artists_of_an_entry_are_those_it_lists_else_the_one_it_names() -> None:
    listed = {
        "artistId": "x",
        "artist": "A & B",
        "artists": [{"id": "a", "name": "A"}, {"id": "b", "name": "B"}],
    }
    assert people(listed) == [("a", "A"), ("b", "B")]
    assert people({"artistId": "x", "artist": "A & B"}) == [("x", "A & B")]
    assert people({"artist": "No ID"}) == []


def starred(days: float) -> str:
    return played(days)  # (the same form)


async def test_artists_are_followed_by_their_affinity(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(new_releases, "MIN_FOLLOWED", 3)  # (enough reach the minimum)
    account = world.account("u1")
    bulk = [
        {
            "id": f"b{n}",
            "artistId": "a8" if n == 0 else f"x{n}",
            "artists": [{"id": "a8" if n == 0 else f"x{n}", "name": f"Bulk {n}"}],
            "starred": starred(10),
        }
        for n in range(60)
    ]  # more than 50 songs favorited on one day: a bulk favoriting
    bulk[0]["artists"][0]["name"] = "Pell Arden"
    account.starred = {
        "artist": [world.artist("a1", "Mira Quill")],
        "album": [{"id": "al", "artistId": "a2", "artist": "Tobin Vale"}],
        "song": [
            {
                "id": "s1",
                "artistId": "a3",
                "artists": [world.artist("a3", "Ines Marrow"), {"id": "a1", "name": "Mira Quill"}],
                "starred": starred(2),
            },
            {"id": "s2", "artistId": "va", "artist": "Various Artists", "starred": starred(2)},
            *bulk,
        ],
    }
    account.recent = [
        {"id": "p1", "artistId": "a4", "artist": "Halden Row", "playCount": 5, "played": played(3)},
        {
            "id": "p2",
            "artistId": "a6",
            "artist": "Corin Ash",
            "playCount": 1,
            "played": played(400),
        },
        {"id": "p6", "artistId": "a7", "artist": "Never Played", "playCount": 0},
        {
            "id": "p7",
            "artistId": "va",
            "artist": "Various Artists",
            "playCount": 99,
            "played": played(1),
        },
    ]
    await world.releases.turn_on("u1", "First")
    await world.releases.check("u1")
    followed = {f.name: (f.favorite, f.played) for f in await world.releases.artists("u1")}
    assert followed == {
        "Mira Quill": (True, False),  # a favorited artist: 2.0
        "Tobin Vale": (True, False),  # a favorited album: 1.5 x ln 2 = 1.04
        "Ines Marrow": (True, False),  # one song favorited by hand: ln 4 = 1.39
        "Halden Row": (False, True),  # five plays three days ago
    }  # one bulk favorite (ln 2 = 0.69) or one play long ago is too little; nobody is nobody
    names = [f.name for f in await world.releases.artists("u1")]
    assert names[0] == "Halden Row"  # the strongest first
    assert (
        "you played Halden Row 5 times, last 3 days ago"
        in (await world.releases.artists("u1"))[0].reason
    )
    assert account.calls[:2] == ["getStarred2", "getAlbumList2"]
    # The first profile reads all ratings once: artists, albums by rating, every song.
    assert account.calls[2:] == ["getArtists", "getAlbumList2", "search3"]
    account.calls.clear()
    world.later(CHECK_SECONDS)
    await world.releases.check("u1")
    assert account.calls == ["getStarred2", "getAlbumList2"]  # ratings weekly


async def test_the_persons_own_choice_wins(world: World) -> None:
    account = world.account("u1")
    account.starred = {
        "artist": [world.artist("a1", "Mira Quill"), world.artist("a2", "Tobin Vale")]
    }
    world.artist("a3", "Ines Marrow")
    world.catalog.add("Mira Quill", release("r1", "Harbor Lights", "Mira Quill", days_ago(2)))
    world.catalog.add("Tobin Vale", release("r2", "Low Tide", "Tobin Vale", days_ago(3)))
    world.catalog.add("Ines Marrow", release("r3", "Salt Year", "Ines Marrow", days_ago(1)))
    await world.releases.turn_on("u1", "First")
    await world.releases.check("u1")
    assert await world.titles("u1") == ["Harbor Lights", "Low Tide"]
    # Stop following takes the artist's releases out at once; Always follow brings the next
    # check forward and ranks the artist with an affinity of at least 3.0.
    await world.releases.follow("u1", "a1", "Mira Quill", "never", source="dashboard")
    await world.releases.follow("u1", "a3", "Ines Marrow", "always", source="agent")
    assert await world.titles("u1") == ["Low Tide"]
    assert (await world.row("u1"))["next_at"] <= world.now
    await world.releases.check("u1")
    assert await world.titles("u1") == ["Salt Year", "Low Tide"]
    followed = {f.name: f.always for f in await world.releases.artists("u1")}
    assert followed == {"Ines Marrow": True, "Tobin Vale": False}
    assert await world.releases.follows("u1") == {
        "a1": ("Mira Quill", "never"),
        "a3": ("Ines Marrow", "always"),
    }
    ranking = await world.releases.ranking("u1")
    assert ranking["test:r3"].reason == "you follow them always, leads it"
    assert ranking["test:r3"].base == 3.0  # lead, so it stays above 1.5 the whole window
    # Back to Automatic: the favorited artist is followed again at the next check.
    await world.releases.follow("u1", "a1", "Mira Quill", "auto", source="dashboard")
    world.later(CHECK_SECONDS)
    await world.releases.check("u1")
    assert "Mira Quill" in {f.name for f in await world.releases.artists("u1")}
    with pytest.raises(ValueError):
        await world.releases.follow("u1", "a1", "Mira Quill", "maybe", source="dashboard")
    # Turning it off keeps the choices.
    await world.releases.turn_off("u1")
    assert await world.releases.follows("u1") == {"a3": ("Ines Marrow", "always")}


async def test_an_explicit_catalog_artist_can_be_followed_before_joining_the_library(
    world: World,
) -> None:
    world.account("u1")
    world.catalog.add("Ines Marrow", release("r3", "Salt Year", "Ines Marrow", days_ago(1)))
    await world.releases.turn_on("u1", "First")
    await world.releases.follow(
        "u1", "sh.ar.test.a.InesMarrow", "Ines Marrow", "always", source="dashboard"
    )
    await world.releases.check("u1")
    assert await world.titles("u1") == ["Salt Year"]
    assert world.catalog.lists == ["a.InesMarrow"]
    assert world.catalog.searches == []


async def test_hidden_and_one_star_artists_are_not_followed_automatically(world: World) -> None:
    account = world.account("u1")
    account.starred = {
        "artist": [world.artist("a1", "Mira Quill"), world.artist("a2", "Tobin Vale")]
    }
    account.artists = [{"id": "a2", "name": "Tobin Vale", "userRating": 1}]
    await world.steering.steer("u1", "hide", "artist", "a1", source="agent")
    await world.releases.turn_on("u1", "First")
    await world.releases.check("u1")
    assert await world.releases.artists("u1") == []
    # With rating steering off, the one-star rating no longer counts.
    await world.steering.set_rating_steering("u1", False, source="dashboard")
    world.later(CHECK_SECONDS)
    await world.releases.check("u1")
    assert [f.name for f in await world.releases.artists("u1")] == ["Tobin Vale"]


async def test_releases_rank_by_score_and_the_newest_list_takes_the_strongest(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = world.account("u1")
    account.starred = {
        "artist": [world.artist("a1", "Mira Quill")],
        "song": [
            {"id": "s1", "artistId": "a2", "artists": [world.artist("a2", "Tobin Vale")],
             "starred": starred(1)},
        ],
    }  # fmt: skip
    account.recent = [
        {"id": "p1", "artistId": "a1", "artist": "Mira Quill", "playCount": 20, "played": played(1)}
    ]
    world.catalog.add(
        "Mira Quill",
        release("r1", "Harbor Lights", "Mira Quill", days_ago(20)),
        release("r2", "Low Glow", "Mira Quill & Corin Ash", days_ago(1)),
        release("r3", "Cinder (feat. Mira Quill)", "Halden Row", days_ago(0)),
    )
    world.catalog.add("Tobin Vale", release("r4", "Paper Kites", "Tobin Vale", days_ago(0)))
    await world.releases.turn_on("u1", "First")
    await world.releases.check("u1")
    ranking = await world.releases.ranking("u1")
    roles = {ref: r.role for ref, r in ranking.items()}
    assert roles == {
        "test:r1": "lead",
        "test:r2": "first",
        "test:r3": "featured",
        "test:r4": "lead",
    }
    # Mira's affinity: 2 ln(1 + ~20) + 2.0 for the favorited artist, about 8.1.
    mira = await world.taste.artist("u1", "a1")
    assert mira is not None and 8.0 < mira.affinity < 8.2
    order = [r.title for r in await world.releases.releases("u1")]
    assert order == ["Low Glow", "Harbor Lights", "Cinder (feat. Mira Quill)", "Paper Kites"]
    scores = [ranking[str(r.ref)].score for r in await world.releases.releases("u1")]
    assert scores == sorted(scores, reverse=True)
    # The second and third of an artist's releases count 0.8 and 0.64.
    low, harbor, cinder = (ranking[f"test:{n}"] for n in ("r2", "r1", "r3"))
    assert harbor.score == pytest.approx(harbor.base * (1 - 0.4 * 20 / 30) * 0.8, abs=1e-3)
    assert cinder.score == pytest.approx(cinder.base * 0.64, abs=1e-3)
    assert low.reason.startswith("you played Mira Quill 20 times, last yesterday")
    assert low.reason.endswith("first of a joint credit")
    # The newest list: at most two of Mira's (Cinder scores 1.5 or more, but is her
    # third), and Tobin's one song favorited by hand gives ln 4 = 1.39, under 1.5 - as
    # fewer than five pass, the best ones join all the same, still two per artist.
    assert cinder.score >= 1.5
    newest = [r.title for r in await world.releases.newest("u1", "First")]
    assert newest == ["Low Glow", "Harbor Lights", "Paper Kites"]
    monkeypatch.setattr(new_releases, "MIN_SHOWN", 0)
    newest = [r.title for r in await world.releases.newest("u1", "First")]
    assert newest == ["Low Glow", "Harbor Lights"]
    saved = await world.store.fetchall("SELECT ref, score FROM new_release_scores")
    assert len(saved) == 4
    await world.steering.steer("u1", "turn_off", "artist", "a1", source="dashboard")
    await world.steering.steer("u1", "boost", "artist", "a2", source="dashboard")
    await world.releases._score("u1", "test")
    changed = await world.releases.ranking("u1")
    assert changed["test:r2"].score == pytest.approx(low.score * 0.25, abs=1e-3)
    assert changed["test:r4"].score == pytest.approx(3.0)
    assert (await world.releases.releases("u1"))[0].title == "Paper Kites"


async def test_a_check_saves_what_is_new_and_missing(world: World) -> None:
    world.account("u1").starred = {"artist": [world.artist("a1", "Mira Quill", "Tin Lantern")]}
    world.catalog.add(
        "Mira Quill",
        release("r1", "Harbor Lights", "Mira Quill", days_ago(2)),
        release("r2", "Tin Lantern", "Mira Quill", days_ago(5)),  # the library has it
        release("r3", "Old Rivers", "Mira Quill", days_ago(31)),  # past the window
        release("r4", "Next Winter", "Mira Quill", days_ago(-4)),  # announced
        release("r5", "Paper Kites", "Mira Quill", "2031"),  # a year alone
        release("r6", "Glass Hours", "Mira Quill", days_ago(20)),
    )
    await world.releases.turn_on("u1", "First")
    await world.releases.check("u1")
    assert await world.titles("u1") == ["Harbor Lights", "Glass Hours"]  # the newest first
    assert (world.catalog.searches, world.catalog.lists) == (["mira quill"], ["a.MiraQuill"])
    status = await world.releases.status("u1")
    assert (status.enabled, status.checked_at, status.state, status.artists) == (True, NOW, "", 1)
    assert (await world.row("u1"))["next_at"] == NOW + CHECK_SECONDS
    # The announced release shows from its day on, and what is past the window goes -
    # from what was saved: the catalog is not asked again within a day's check.
    world.later(5 * 3600)
    await world.releases.check("u1")
    assert len(world.catalog.lists) == 1
    world.later(4 * 86400)
    # (Listed last until the day's check ranks it.)
    assert await world.titles("u1") == ["Harbor Lights", "Glass Hours", "Next Winter"]
    await world.releases.check("u1")
    assert await world.titles("u1") == ["Next Winter", "Harbor Lights", "Glass Hours"]
    world.later(27 * 86400)
    assert await world.titles("u1") == ["Next Winter"]


async def test_the_artist_each_saved_release_was_listed_for_is_named(world: World) -> None:
    kali, bo = CatalogRef("test", "a.KaliFen"), CatalogRef("test", "a.BoSand")
    world.account("u1").starred = {
        "artist": [world.artist("a1", "Kali Fen"), world.artist("a2", "Bo Sand")]
    }
    joined = replace(release("r1", "Devour", "Kali Fen & Orrin Pike", days_ago(2)),
                     artist_refs=(kali,))  # fmt: skip
    world.catalog.add("Kali Fen", joined)
    world.catalog.add(
        "Bo Sand",
        replace(release("r2", "Tide", "Bo Sand", days_ago(3)), artist_refs=(bo,)),
    )
    await world.releases.turn_on("u1", "First")
    await world.releases.check("u1")
    assert await world.releases.names("u1") == {kali: "Kali Fen", bo: "Bo Sand"}
    # Bo Sand's list names Kali Fen's item alone: told two ways, it has no name.
    world.catalog.add(
        "Bo Sand",
        replace(release("r3", "Salt", "Kali Fen & Bo Sand", days_ago(4)), artist_refs=(kali,)),
    )
    world.later(CHECK_SECONDS)
    await world.releases.check("u1")
    assert await world.releases.names("u1") == {}
    assert await world.releases.names("nobody") == {}


async def test_a_day_asks_about_so_many_artists_the_strongest_first(world: World) -> None:
    names = ["Ada North", "Bo Sand", "Cy Reed"]
    account = world.account("u1")
    account.starred = {"artist": [world.artist(f"a{n}", name) for n, name in enumerate(names)]}
    account.recent = [
        {"id": "p1", "artistId": "a2", "artist": "Cy Reed", "playCount": 9, "played": played(1)},
        {"id": "p2", "artistId": "a1", "artist": "Bo Sand", "playCount": 2, "played": played(1)},
    ]
    for name in names:
        world.catalog.add(name, release(f"r.{name[:2]}", f"{name} Live", name, days_ago(1)))
    world.releases.artists_per_day = 2
    await world.releases.turn_on("u1", "First")
    await world.releases.check("u1")
    assert world.catalog.searches == ["cy reed", "bo sand"]
    world.later(CHECK_SECONDS)
    await world.releases.check("u1")
    # The one never looked at first, then the strongest again.
    assert world.catalog.searches[2:] == ["ada north", "cy reed"]
    assert sorted(await world.titles("u1")) == [f"{name} Live" for name in names]


async def test_a_catalog_that_fails_leaves_what_was_saved(world: World) -> None:
    world.account("u1").starred = {"artist": [world.artist("a1", "Mira Quill")]}
    world.catalog.add("Mira Quill", release("r1", "Harbor Lights", "Mira Quill", days_ago(2)))
    await world.releases.turn_on("u1", "First")
    await world.releases.check("u1")
    world.later(CHECK_SECONDS)
    world.catalog.failing = CatalogError("unavailable", "no answer")
    await world.releases.check("u1")
    assert await world.titles("u1") == ["Harbor Lights"]
    row = await world.row("u1")
    assert (row["state"], row["next_at"]) == ("unavailable", world.now + RETRY_SECONDS)
    assert row["checked_at"] == NOW  # the last check that finished
    world.catalog.failing = None
    world.later(RETRY_SECONDS)
    assert await world.releases.check_due() == 1
    assert (await world.row("u1"))["state"] == ""


async def test_navidrome_down_ends_the_check_without_losing_anything(world: World) -> None:
    world.account("u1").starred = {"artist": [world.artist("a1", "Mira Quill")]}
    world.catalog.add("Mira Quill", release("r1", "Harbor Lights", "Mira Quill", days_ago(2)))
    await world.releases.turn_on("u1", "First")
    await world.releases.check("u1")
    world.later(CHECK_SECONDS)
    world.account("u1").down = True
    await world.releases.check("u1")
    assert (await world.row("u1"))["state"] == "unavailable"
    assert await world.titles("u1") == ["Harbor Lights"]
    assert [f.name for f in await world.releases.artists("u1")] == ["Mira Quill"]


async def test_an_account_whose_sign_in_is_refused_is_not_checked(world: World) -> None:
    world.account("u1").refused = True
    await world.releases.turn_on("u1", "First")
    await world.releases.check("u1")
    row = await world.row("u1")
    assert (row["state"], row["checked_at"]) == ("sign_in", None)
    assert world.catalog.searches == [] and world.releases.checks == 0


async def test_an_artist_no_longer_followed_takes_its_releases_along(world: World) -> None:
    account = world.account("u1")
    account.starred = {
        "artist": [world.artist("a1", "Mira Quill"), world.artist("a2", "Tobin Vale")]
    }
    world.catalog.add("Mira Quill", release("r1", "Harbor Lights", "Mira Quill", days_ago(2)))
    world.catalog.add("Tobin Vale", release("r2", "Low Tide", "Tobin Vale", days_ago(3)))
    await world.releases.turn_on("u1", "First")
    await world.releases.check("u1")
    assert await world.titles("u1") == ["Harbor Lights", "Low Tide"]
    account.starred = {"artist": [{"id": "a2", "name": "Tobin Vale"}]}
    world.later(CHECK_SECONDS)
    await world.releases.check("u1")
    assert await world.titles("u1") == ["Low Tide"]
    assert [f.name for f in await world.releases.artists("u1")] == ["Tobin Vale"]


async def test_each_account_has_its_own_list_and_shares_the_catalogs_answers(world: World) -> None:
    mira, tobin = world.artist("a1", "Mira Quill"), world.artist("a2", "Tobin Vale")
    world.account("u1").starred = {"artist": [mira]}
    world.account("u2").starred = {"artist": [mira, tobin]}
    world.catalog.add("Mira Quill", release("r1", "Harbor Lights", "Mira Quill", days_ago(2)))
    world.catalog.add("Tobin Vale", release("r2", "Low Tide", "Tobin Vale", days_ago(3)))
    await world.releases.turn_on("u1", "First")
    await world.releases.turn_on("u2", "second")
    assert await world.releases.check_due() == 2
    assert await world.titles("u1") == ["Harbor Lights"]
    assert await world.titles("u2") == ["Harbor Lights", "Low Tide"]
    assert world.catalog.lists == ["a.MiraQuill", "a.TobinVale"]  # each artist asked once
    assert await world.titles("u3") == []
    assert (await world.releases.status("u3")).enabled is False
    # Requests name accounts: without case, and only those that turned it on.
    assert world.releases.account_of("FIRST") == "u1"
    assert world.releases.account_of("Second") == "u2"
    assert world.releases.account_of("third") is None
    await world.releases.seen("u1", "renamed")
    assert world.releases.account_of("renamed") == "u1"
    assert world.releases.account_of("first") is None
    await world.releases.load()  # as after a restart
    assert world.releases.account_of("Renamed") == "u1"


async def test_turning_it_off_removes_what_was_kept(world: World) -> None:
    world.account("u1").starred = {"artist": [world.artist("a1", "Mira Quill")]}
    world.catalog.add("Mira Quill", release("r1", "Harbor Lights", "Mira Quill", days_ago(2)))
    await world.releases.turn_on("u1", "First")
    await world.releases.check("u1")
    await world.releases.turn_off("u1")
    assert await world.titles("u1") == []
    assert world.releases.account_of("first") is None
    for table in ("new_release_accounts", "new_release_artists", "new_releases"):
        assert await world.store.fetchall(f"SELECT * FROM {table}") == []  # noqa: S608
    await world.releases.check("u1")  # a check of an account that turned it off: nothing
    assert await world.store.fetchall("SELECT * FROM new_release_artists") == []


async def test_the_window_of_zero_turns_it_off_for_everyone(world: World) -> None:
    world.account("u1").starred = {"artist": [world.artist("a1", "Mira Quill")]}
    world.catalog.add("Mira Quill", release("r1", "Harbor Lights", "Mira Quill", days_ago(2)))
    await world.releases.turn_on("u1", "First")
    await world.releases.check("u1")
    world.releases.days = 0
    assert world.releases.available is False
    assert await world.titles("u1") == []
    world.later(CHECK_SECONDS)
    await world.releases.check("u1")
    assert world.catalog.searches == ["mira quill"]  # nothing asked again
    world.releases.days = 30
    assert await world.titles("u1") == ["Harbor Lights"]


async def test_one_accounts_failure_does_not_hold_back_the_others(world: World) -> None:
    mira = world.artist("a1", "Mira Quill")
    world.account("u1").starred = {"artist": [mira]}
    world.account("u2").starred = {"artist": [mira]}
    world.catalog.add("Mira Quill", release("r1", "Harbor Lights", "Mira Quill", days_ago(2)))
    await world.releases.turn_on("u1", "First")
    await world.releases.turn_on("u2", "Second")
    inner = world.releases._keep_artists

    async def broken(owner: str, followed: Any) -> None:
        if owner == "u1":
            raise RuntimeError("unexpected")
        await inner(owner, followed)

    world.releases._keep_artists = broken  # type: ignore[method-assign]
    assert await world.releases.check_due() == 2
    assert await world.titles("u2") == ["Harbor Lights"]
    row = await world.row("u1")
    assert (row["state"], row["next_at"]) == ("unavailable", NOW + RETRY_SECONDS)
    world.releases._keep_artists = inner  # type: ignore[method-assign]
    world.later(RETRY_SECONDS)
    assert await world.releases.check_due() == 1  # only the one that failed is due
    assert await world.titles("u1") == ["Harbor Lights"]


async def test_stop_following_ranks_a_shared_release_through_the_others(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = world.account("u1")
    account.starred = {
        "artist": [world.artist("a1", "Mira Quill"), world.artist("a2", "Tobin Vale")]
    }
    account.recent = [
        {"id": "p1", "artistId": "a1", "artist": "Mira Quill", "playCount": 9, "played": played(1)}
    ]
    shared = release("r1", "Low Glow", "Mira Quill & Tobin Vale", days_ago(1))
    world.catalog.add("Mira Quill", shared)
    world.catalog.add("Tobin Vale", shared)
    await world.releases.turn_on("u1", "First")
    await world.releases.check("u1")
    assert (await world.releases.ranking("u1"))["test:r1"].artist_id == "a1"
    await world.releases.follow("u1", "a1", "Mira Quill", "never", source="dashboard")
    ranked = (await world.releases.ranking("u1"))["test:r1"]
    assert (ranked.artist_id, ranked.role) == ("a2", "co")
    # A check that read Mira as followed before she was stopped writes nothing of hers back.
    catalog = world.releases.catalog
    assert catalog is not None
    await world.releases._found("u1", "a1", catalog, [shared])
    rows = await world.store.fetchall("SELECT artist_id FROM new_releases")
    assert [r[0] for r in rows] == ["a2"]


async def test_a_list_request_shows_the_last_ranking_and_computes_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.account("u1").starred = {"artist": [world.artist("a1", "Mira Quill")]}
    world.catalog.add(
        "Mira Quill",
        release("r1", "Harbor Lights", "Mira Quill", days_ago(2)),
        release("r2", "Low Tide", "Mira Quill", days_ago(1)),
    )
    await world.releases.turn_on("u1", "First")
    await world.releases.check("u1")
    assert await world.titles("u1") == ["Low Tide", "Harbor Lights"]
    # The stored ranking says otherwise (as a later check might): a cold request follows it.
    await world.store.execute("UPDATE new_release_scores SET score = 9 WHERE ref = 'test:r1'")
    world.releases._lists.clear()

    def no_ranking(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a request ranked")

    monkeypatch.setattr(new_releases, "rank", no_ranking)
    assert await world.titles("u1") == ["Harbor Lights", "Low Tide"]
    # The next day too: the ranking is the check's, not the request's.
    world.later(86400)
    world.releases._lists.clear()
    assert await world.titles("u1") == ["Harbor Lights", "Low Tide"]
    # After an upgrade, saved releases can still be waiting for their first score.
    # The best-five fallback has no basis for picking one of those.
    await world.store.execute("DELETE FROM new_release_scores WHERE ref = 'test:r1'")
    world.releases._lists.clear()
    assert [r.title for r in await world.releases.newest("u1", "First")] == ["Low Tide"]


def test_a_check_takes_the_strongest_first_and_a_quarter_for_those_not_seen_for_a_week() -> None:
    artists = [
        ("a1", "Ada", 9.0, False),
        ("a2", "Bo", 5.0, True),  # not looked at for a week
        ("a3", "Cy", 1.2, True),
        ("a4", "Di", 7.0, False),
        ("a5", "Ed", 1.1, True),
    ]
    # A budget of 8: two go to those not looked at for a week, the strongest of them.
    order = [ident for ident, _ in check_order(artists, 8)]
    assert order == ["a2", "a3", "a1", "a4", "a5"]
    # A budget of 4: one.
    assert [ident for ident, _ in check_order(artists, 4)] == ["a2", "a1", "a4", "a3", "a5"]


async def test_with_few_artists_at_the_minimum_the_strongest_are_followed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(new_releases, "MIN_FOLLOWED", 4)
    account = world.account("u1")
    # One favorited artist reaches 1.0; the others have a little affinity each, from
    # plays long ago, the strongest the most played.
    account.starred = {"artist": [world.artist("a0", "Mira Quill")]}
    account.recent = [
        {"id": f"p{n}", "artistId": f"a{n}", "artist": name, "playCount": count,
         "played": played(300)}
        for n, name, count in (
            (1, "Tobin Vale", 4), (2, "Ines Marrow", 3), (3, "Halden Row", 2),
            (4, "Corin Ash", 1), (5, "Pell Arden", 5),
        )
    ]  # fmt: skip
    # Stop following still wins, and a hidden artist is not followed automatically.
    await world.releases.follow("u1", "a5", "Pell Arden", "never", source="dashboard")
    await world.steering.steer("u1", "hide", "artist", "a2", source="agent")
    await world.releases.turn_on("u1", "First")
    await world.releases.check("u1")
    names = [f.name for f in await world.releases.artists("u1")]
    assert names == ["Mira Quill", "Tobin Vale", "Halden Row", "Corin Ash"]
    assert all(a.affinity < 1.0 for a in await world.taste.artists("u1") if a.name != "Mira Quill")

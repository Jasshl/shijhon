# ruff: noqa: S608 -- SQL comes from the validated shared policy.
"""Each account's Your library: what it keeps (Keep), never what it plays or rates (Listen
and Rate), and its hand choices.

Keep: its imports (every original while originals are shared), a favorited song (that
song), a favorited album (the whole album), an explicit add (the whole album), and a hand
addition on the Collection page (the whole album). A favorited artist adds nothing; the
artists list shows it. Taking a reason back takes out what it brought. A hand choice wins.
Custom libraries hold hand choices only.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import parse_qsl, urlencode
from xml.sax.saxutils import escape

import anyio
import anyio.abc
import httpx
import pytest

from shijhon.access import Principal
from shijhon.catalog.model import (
    CatalogRef,
    CatalogRelease,
    CatalogTrack,
    ReleaseKind,
    release_data,
)
from shijhon.collection import reasons as reasons_module
from shijhon.collection.contracts import Query
from shijhon.collection.history import History, queue_pending
from shijhon.collection.origins import Origins
from shijhon.collection.policy import (
    favorite_artists,
    kept_albums,
    levels,
    library_profile_id,
    predicate,
)
from shijhon.collection.reasons import Favorites, Reasons
from shijhon.collection.service import Collection
from shijhon.proxy.params import RestCall
from shijhon.store import Store, apply_migrations
from shijhon.store.db import load_migrations
from shijhon.views.answers import LibraryAnswer
from shijhon.views.collection_requests import CollectionRequests
from tests.unit.database import open_store
from tests.unit.test_collection import FakeAccess, finish, song
from tests.unit.test_collection_personal import credit, mutate
from tests.unit.upgrades import old_profile_id

pytestmark = pytest.mark.anyio


def full(read: Any) -> Any:
    """A whole read of the favorites ``read`` gives."""

    async def starred() -> Favorites:
        return Favorites(await read())

    return starred


SONGS = [f"s{n}" for n in range(1, 12)]


def default_profile_id(owner: str) -> str:
    """The membership profile of the built-in library All before schema 52."""
    return old_profile_id(owner, "all")


def library_rows() -> list[dict[str, Any]]:
    """a1: an original and two catalog songs; a2-a5: catalog songs only (a5 by another
    artist, r5)."""

    def catalog(n: int, album: str, **extra: Any) -> dict[str, Any]:
        return song(n, path=f"_shijhon/{n}.flac", albumId=album, album=album.upper(), **extra)

    return [
        song(1, path="Original/1.flac"),
        catalog(2, "a1"),
        catalog(3, "a1"),
        catalog(4, "a2"),  # its s4 is favorited
        catalog(5, "a2"),
        catalog(6, "a3"),  # the album is favorited
        catalog(7, "a3"),
        catalog(8, "a4"),
        catalog(9, "a4"),
        catalog(10, "a5", artistId="r5", artist="Paper Field"),
        catalog(11, "a5", artistId="r5", artist="Paper Field"),
    ]


async def open_library(path: Path, *, personal: bool = False) -> tuple[Store, Collection]:
    store = await open_store(path)
    service = Collection(store, FakeAccess(library_rows()))
    if personal:
        await Origins(store).initialize_personal("1")
    else:
        await Origins(store).initialize_legacy("1")
    await service.refresh("one", "1")
    return store, service


async def favorite(store: Store, owner: str, kind: str, item: str) -> None:
    await store.execute("INSERT INTO collection_favorites VALUES (?,'1',?,?)", [owner, kind, item])


async def unfavorite(store: Store, owner: str, kind: str, item: str) -> None:
    await store.execute(
        "DELETE FROM collection_favorites WHERE owner_id=? AND kind=? AND item_id=?",
        [owner, kind, item],
    )


async def added(store: Store, owner: str, *songs: str) -> None:
    """Explicit adds of these catalog songs' albums (as ``CollectionRequests.added``
    records them: by the release, with the album Navidrome showed)."""
    for ident in songs:
        await store.execute(
            "INSERT OR IGNORE INTO collection_reasons(owner_id,library_id,reason,item,at,"
            "album_id) SELECT ?,'1','add','test:' || album_id,?,album_id FROM collection_tracks"
            " WHERE library_id='1' AND song_id=?",
            [owner, time.time(), ident],
        )


async def played(
    store: Store, owner: str, *songs: str, activity: int = 1, at: float | None = None
) -> None:
    """The account's activity on these catalog songs, as ``History.record_catalog`` keeps
    it (``activity`` 0: a choice on the Collection page; ``at``: a play then)."""
    for ident in songs:
        await store.execute(
            "INSERT INTO collection_history(owner_id,library_id,track_key,added_at,activity,"
            "played_at) VALUES (?,'1',?,?,?,?) ON CONFLICT DO UPDATE SET"
            " activity=max(activity,excluded.activity),played_at=max(played_at,excluded.played_at)",
            [owner, "catalog:" + ident, time.time(), activity, at or 0.0],
        )


async def recorded(store: Store, owner: str = "one") -> set[str]:
    """The catalog songs recorded as the account's activity (Listen and Rate)."""
    rows = await store.fetchall(
        "SELECT track_key FROM collection_history WHERE owner_id=? AND activity=1", [owner]
    )
    return {str(r["track_key"]).removeprefix("catalog:") for r in rows}


async def reasons_of_one(store: Store) -> None:
    await favorite(store, "one", "song", "s4")
    await favorite(store, "one", "album", "a3")


async def visible(service: Collection, owner: str = "one", profile: str = "library") -> set[str]:
    return set(await service.visible_song_ids(owner, "1", SONGS, profile_id=profile))


async def levels_of(store: Store, owner: str = "one", profile: str | None = None) -> dict[str, int]:
    """Each song's levels in the account's selection (songs 1, albums 2, artists 4)."""
    found = levels(owner, "1", song_expression="t.song_id", profile_id=profile)
    rows = await store.fetchall(
        f"SELECT t.song_id,({found.sql}) AS levels FROM collection_tracks t"
        " WHERE t.library_id='1' ORDER BY t.song_id",
        found.params,
    )
    return {str(r["song_id"]): int(r["levels"]) for r in rows if r["levels"]}


async def artists_of(store: Store, owner: str = "one", profile: str | None = None) -> set[str]:
    """The artists the account's artists list shows because it favorited them."""
    found = favorite_artists(owner, "1", profile_id=profile)
    return {str(r[0]) for r in await store.fetchall(found.sql, found.params)}


@pytest.fixture
async def legacy(tmp_path: Path) -> Any:
    store, service = await open_library(tmp_path / "reasons.db")
    await reasons_of_one(store)
    try:
        yield store, service
    finally:
        await store.close()


# The shared original's album, the favorited song and the favorited album.
KEPT_BY_ONE = {"s1", "s2", "s3", "s4", "s6", "s7"}


async def test_your_library_holds_what_the_account_keeps(legacy: Any) -> None:
    store, service = legacy
    assert await visible(service) == KEPT_BY_ONE
    rows = await store.fetchall(kept_albums("one", "1").sql, kept_albums("one", "1").params)
    assert sorted(r[0] for r in rows) == ["a1", "a3"]  # one row per album held as an album
    # Listen and Rate add nothing: plays, ratings, playlists, downloads...
    await played(store, "one", "s10", "s8", at=time.time())
    assert await visible(service) == KEPT_BY_ONE
    # An explicit add keeps its whole album.
    await added(store, "one", "s10")
    assert await visible(service) == KEPT_BY_ONE | {"s10", "s11"}
    # Custom libraries hold what they started with, and change only by hand.
    based = await service.create_profile("one", "Copy", start="library")
    empty = await service.create_profile("one", "Empty", start="empty")
    assert await visible(service, profile=based) == KEPT_BY_ONE | {"s10", "s11"}
    assert await visible(service, profile=empty) == set()
    await favorite(store, "one", "song", "s9")
    assert await visible(service, profile=based) == KEPT_BY_ONE | {"s10", "s11"}
    assert "s9" in await visible(service)
    # Another account's favorites, adds and plays bring it nothing: only the shared
    # original's album.
    await favorite(store, "two", "album", "a4")
    await added(store, "two", "s5")
    await played(store, "two", "s2")
    assert await visible(service, "two") == {"s1", "s2", "s3", "s4", "s5", "s8", "s9"}
    assert await visible(service) == KEPT_BY_ONE | {"s9", "s10", "s11"}
    assert await visible(service, "new") == {"s1", "s2", "s3"}  # the shared original


async def test_album_lists_show_whole_albums_or_every_album_with_a_kept_song(
    legacy: Any,
) -> None:
    store, service = legacy
    whole = await levels_of(store)
    # A favorited song is a song (in the songs list), not a listed album or artist.
    assert whole == {"s1": 7, "s2": 7, "s3": 7, "s4": 1, "s6": 7, "s7": 7}
    # A favorited artist adds no song; with whole albums, the artists list shows it, by
    # its own ID (not by the artist of a song it shares).
    await favorite(store, "one", "artist", "r5")
    assert await levels_of(store) == whole
    assert await artists_of(store) == {"r5"}
    assert "s10" not in await visible(service)
    # Every album with a kept song: the favorite's album and artist are listed too, and
    # the artists list holds the artists of kept songs only.
    await service.set_album_list("one", "any")
    assert await service.album_list("one") == "any"
    assert await levels_of(store) == {**whole, "s4": 7}
    assert await artists_of(store) == set()
    # Another account keeps its own setting; a custom library holds every level.
    assert (await levels_of(store, "two")).get("s4") is None
    custom = await service.create_profile("one", "Mine", start="empty")
    await mutate(service, profile=custom, selected=["catalog:s4"])
    assert await levels_of(store, profile=custom) == {"s4": 7, "s5": 7}
    assert await artists_of(store, profile=custom) == set()
    await service.set_album_list("one", "whole")
    assert await levels_of(store) == whole and await artists_of(store) == {"r5"}
    with pytest.raises(Exception, match="albums"):
        await service.set_album_list("one", "some")


async def test_taking_a_reason_back_takes_out_what_it_brought(legacy: Any) -> None:
    store, service = legacy
    await added(store, "one", "s10")
    await unfavorite(store, "one", "song", "s4")
    await unfavorite(store, "one", "album", "a3")
    await store.execute("DELETE FROM collection_reasons WHERE reason='add'")
    assert await visible(service) == {"s1", "s2", "s3"}
    # The reasons table follows the favorites both ways.
    reasons = await store.fetchall("SELECT reason,item FROM collection_reasons ORDER BY reason")
    assert [tuple(r) for r in reasons] == []
    await favorite(store, "one", "album", "a3")
    reasons = await store.fetchall("SELECT reason,item FROM collection_reasons")
    assert [tuple(r) for r in reasons] == [("favorite_album", "a3")]
    # Another reason or a hand choice keeps what one reason taken back brought.
    await added(store, "one", "s6")
    await unfavorite(store, "one", "album", "a3")
    assert {"s6", "s7"} <= await visible(service)
    await store.execute("DELETE FROM collection_reasons WHERE reason='add'")
    await mutate(service, selected=["catalog:s7"])
    assert {"s6", "s7"} <= await visible(service)  # a song added by hand brings its album
    # A favorite of a song that is not in the library index brings in nothing; neither
    # does a song no longer in the library.
    await favorite(store, "one", "song", "never-indexed")
    await store.execute("UPDATE collection_tracks SET present=0 WHERE song_id='s9'")
    await favorite(store, "one", "song", "s9")
    assert "s9" not in await visible(service)


async def test_the_predicate_counts_and_pages_with_the_rules(legacy: Any) -> None:
    store, service = legacy
    await added(store, "one", "s10")
    pred = predicate("one", "1", song_expression="t.song_id", profile_id="library")
    sql = " FROM collection_tracks t WHERE " + pred.sql
    assert (await store.fetchone("SELECT count(*) n" + sql, pred.params))["n"] == 8
    page = await store.fetchall(
        "SELECT t.song_id" + sql + " ORDER BY t.song_id LIMIT 2 OFFSET 3", pred.params
    )
    assert [r["song_id"] for r in page] == ["s2", "s3"]  # (s1, s10, s11 first)
    # The active library when none is named.
    custom = await service.create_profile("one", "Two", start="empty")
    await mutate(service, profile=custom, selected=["catalog:s8"])
    await service.activate_profile("one", custom)
    active = predicate("one", "1", song_expression="t.song_id")
    query = "SELECT count(*) n" + sql.replace(pred.sql, active.sql)
    assert (await store.fetchone(query, active.params))["n"] == 2


async def test_personal_mode_counts_only_the_account_s_own_originals(tmp_path: Path) -> None:
    store, service = await open_library(tmp_path / "personal.db", personal=True)
    try:
        assert await visible(service) == set()
        await credit(service, "one", 1)
        assert await visible(service) == {"s1", "s2", "s3"}
        assert await visible(service, "two") == set()
        await played(store, "two", "s2", at=time.time())
        assert await visible(service, "two") == set()
        await added(store, "two", "s10")
        assert await visible(service, "two") == {"s10", "s11"}
        assert await visible(service) == {"s1", "s2", "s3"}
    finally:
        await store.close()


async def test_a_hand_choice_wins_and_undo_takes_it_back(legacy: Any) -> None:
    store, service = legacy
    # Removed by hand: out, also a song of an import's album and of a favorited album.
    removal, reviewed, applied = await mutate(
        service, selected=["catalog:s2", "catalog:s7"], action="remove"
    )
    assert reviewed["affected"] == applied["changed"] == 2
    assert (await service.operation("one", removal))["selection"] == "library"
    assert await visible(service) == KEPT_BY_ONE - {"s2", "s7"}
    # A removal wins over the account's own imports too.
    await mutate(service, selected=["native:s1"], action="remove")
    assert "s1" not in await visible(service)
    # Added by hand: the whole album, recorded as a hand reason.
    addition, _, _ = await mutate(service, selected=["catalog:s9"])
    assert {"s8", "s9"} <= await visible(service)
    reasons = await store.fetchall("SELECT item FROM collection_reasons WHERE reason='hand'")
    assert [r["item"] for r in reasons] == ["catalog:s9"]
    # Undo is symmetric: the album goes again, and so does its reason.
    undo = await finish(service, await service.undo("one", addition))
    assert undo["changed"] == 1 and undo["selection"] == "library"
    assert not {"s8", "s9"} & await visible(service)
    assert not await store.fetchone("SELECT 1 FROM collection_reasons WHERE reason='hand'")
    undo = await finish(service, await service.undo("one", removal))
    assert undo["changed"] == 2
    assert await visible(service) == KEPT_BY_ONE - {"s1"}
    row = await store.fetchone(
        "SELECT saved FROM collection_membership WHERE track_key='catalog:s2' AND profile_id=?",
        [library_profile_id("one")],
    )
    assert row["saved"] is None
    # Your library's choices are in its own profile.
    profiles = {
        r["profile_id"]
        for r in await store.fetchall("SELECT profile_id FROM collection_membership")
    }
    assert profiles == {library_profile_id("one")}


async def test_review_and_change_count_the_songs_a_rule_shows(legacy: Any) -> None:
    _store, service = legacy
    query = Query(view="all", scope="album")
    operation, reviewed, applied = await mutate(
        service, query=query, selected=["a3"], action="remove"
    )
    # Both songs of the favorite album leave: the review and the change say so.
    assert reviewed["total"] == reviewed["affected"] == applied["changed"] == 2
    assert await visible(service) == KEPT_BY_ONE - {"s6", "s7"}
    undo = await finish(service, await service.undo("one", operation))
    assert undo["changed"] == 2 and undo["skipped"] == 0
    assert await visible(service) == KEPT_BY_ONE
    # Adding what a rule already shows changes nothing anyone sees.
    _, reviewed, applied = await mutate(service, query=query, selected=["a1"])
    assert reviewed["total"] == 3 and reviewed["affected"] == applied["changed"] == 0
    # Removing what the library never held changes nothing.
    _, reviewed, _ = await mutate(service, query=query, selected=["a4"], action="remove")
    assert reviewed["total"] == 2 and reviewed["affected"] == 0
    assert (await service.operation("one", operation))["profile_id"] == library_profile_id("one")
    custom = await service.create_profile("one", "Custom")
    ident = await service.prepare(
        "one", "1", query, profile_id=custom, action="save", selected=["a5"], request_key="c"
    )
    assert (await finish(service, ident))["selection"] == ""


async def test_the_collection_page_shows_the_library_and_what_you_collected(
    legacy: Any,
) -> None:
    store, service = legacy
    now = time.time()
    await played(store, "one", "s10", at=now)
    await played(store, "one", "s8", at=now - 100 * 86400)

    async def keys(view: str, pool: str = "personal", profile: str = "library") -> set[str]:
        listing = await service.browse(
            "one", "1", Query(view=view, scope="song", pool=pool), profile_id=profile
        )
        return {row["item_key"] for row in listing["rows"]}

    kept = {"native:s1"} | {f"catalog:{s}" for s in KEPT_BY_ONE - {"s1"}}
    assert await keys("saved") == kept
    listing = await service.browse(
        "one", "1", Query(view="saved", scope="song", pool="personal"), profile_id="library"
    )
    assert listing["counts"] == {"all_count": 8, "saved_count": 6, "unsaved_count": 2}
    # Not in this library: the music the account collected (what it played) that the
    # library does not hold.
    assert await keys("unsaved") == {"catalog:s10", "catalog:s8"}
    # Recently played: catalog music played in the last 90 days that its Your library
    # does not hold (also while a custom library is browsed).
    assert await keys("played") == {"catalog:s10"}
    await added(store, "one", "s10")
    assert await keys("played") == set()
    empty = await service.create_profile("one", "E", start="empty")
    assert await keys("played", profile=empty) == set()
    await played(store, "one", "s9", at=now)
    assert await keys("played") == await keys("played", profile=empty) == {"catalog:s9"}
    # Everything on the server: also what nobody's rule brought in for this account.
    assert await keys("unsaved", "server") == {"catalog:s5", "catalog:s8", "catalog:s9"}
    await mutate(service, selected=["catalog:s3"], action="remove")
    assert "catalog:s3" in await keys("unsaved")  # removed, still the account's music
    albums = await service.browse(
        "one", "1", Query(view="all", scope="album", album_id="a1"), profile_id="library"
    )
    [row] = albums["rows"]
    assert row["all_tracks"] == 3 and row["full_saved"] == 2 and row["editable"] == 1
    for origin, expected in (("imported", {"native:s1"}), ("catalog", 10)):
        listing = await service.browse(
            "one",
            "1",
            Query(view="all", scope="song", pool="server", origin=origin, limit=40),
            profile_id="library",
        )
        found = {row["item_key"] for row in listing["rows"]}
        assert found == expected if isinstance(expected, set) else len(found) == expected


async def test_a_copy_holds_what_its_library_holds_as_its_own_choices(legacy: Any) -> None:
    store, service = legacy
    await added(store, "one", "s10")
    await mutate(service, selected=["catalog:s2"], action="remove")
    await mutate(service, selected=["native:s1"], action="remove")
    expected = await visible(service)
    copy = await service.create_profile("one", "Copy", start="copy", source="library")
    assert await visible(service, profile=copy) == expected
    rows = {
        r["track_key"]: r["saved"]
        for r in await store.fetchall(
            "SELECT track_key,saved FROM collection_membership WHERE profile_id=?", [copy]
        )
    }
    assert rows["catalog:s2"] == 0 and rows["catalog:s10"] == 1 and rows["catalog:s3"] == 1
    assert rows["native:s1"] == 0  # removed by hand over its album's import
    assert rows["catalog:s5"] == 0  # the favorite's album holds the favorite alone
    # The copy is explicit: a later favorite changes Your library, not the copy.
    await favorite(store, "one", "song", "s11")
    await favorite(store, "one", "album", "a4")
    assert await visible(service, profile=copy) == expected
    await unfavorite(store, "one", "album", "a3")
    assert await visible(service, profile=copy) == expected
    assert (await service.profile("one"))["id"] == library_profile_id("one")


async def test_a_copy_after_remove_and_undo_keeps_what_the_library_shows(legacy: Any) -> None:
    """Remove then Undo leaves a NULL choice, and Your library shows the song by its
    album's rule again; a copy holds it too. A removal still in place stays one."""
    store, service = legacy
    removal, _, _ = await mutate(service, selected=["catalog:s7"], action="remove")
    await finish(service, await service.undo("one", removal))
    await mutate(service, selected=["catalog:s3"], action="remove")
    row = await store.fetchone(
        "SELECT saved FROM collection_membership WHERE track_key='catalog:s7'"
    )
    assert row is not None and row["saved"] is None
    expected = await visible(service)
    assert "s7" in expected and "s3" not in expected
    copy = await service.create_profile("one", "After undo", start="copy", source="library")
    assert await visible(service, profile=copy) == expected
    rows = {
        r["track_key"]: r["saved"]
        for r in await store.fetchall(
            "SELECT track_key,saved FROM collection_membership WHERE profile_id=?", [copy]
        )
    }
    assert rows["catalog:s7"] == 1 and rows["catalog:s3"] == 0


async def test_your_library_s_name_and_profile_are_kept_apart(legacy: Any) -> None:
    _store, service = legacy
    for name in ("Your library", "your LIBRARY"):
        with pytest.raises(Exception, match="other than Your library"):
            await service.create_profile("one", name)
    profile = await service.profile("one", "library")
    assert profile["id"] == library_profile_id("one") and profile["builtin"]
    assert profile["name"] == "Your library"
    # Its membership profile's ID names the same library.
    assert (await service.profile("one", profile["id"]))["selection_id"] == "library"
    with pytest.raises(Exception, match="stays available"):
        await service.archive_profile("one", profile["id"])
    with pytest.raises(Exception, match="keeps its name"):
        await service.rename_profile("one", "library", "Mine")
    for removed in ("all", "original", "shijhon"):
        with pytest.raises(Exception, match="unavailable"):
            await service.profile("one", removed)


def test_the_migration_records_the_songs_imports_published_before() -> None:
    migrations = load_migrations(
        Path(__file__).parents[2] / "src" / "shijhon" / "store" / "migrations"
    )
    before = next(i for i, (_, name, _) in enumerate(migrations) if name.startswith("0020_"))
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.execute("PRAGMA foreign_keys=ON")
    assert apply_migrations(conn, migrations[:before]) == before
    conn.execute(
        "INSERT INTO playlist_owners(id,username,connection,generation)"
        " VALUES ('owner','admin','{}','g')"
    )
    for mix in ("imported", "described", "broken", "unpublished"):
        conn.execute(
            "INSERT INTO playlist_mixes(id,owner,definition) VALUES (?,'owner','{}')", [mix]
        )
    for mix in ("imported", "broken", "unpublished"):
        conn.execute(
            "INSERT INTO playlist_imports(id,owner,library,request_key,input_hash,input)"
            " VALUES (?,'owner','1',?,'h','')",
            [mix, mix],
        )
    for ident, mix, created, state, data in (
        ("first", "imported", 1, "published", {"native_ids": ["old-1", "both"]}),
        ("last", "imported", 2, "published", {"native_ids": ["both", "new-1", "both", ""]}),
        ("later", "imported", 3, "failed", {"native_ids": ["failed-1"]}),
        ("generated", "described", 1, "published", {"native_ids": ["described-1"]}),
        ("unpublished", "unpublished", 1, "preview", {"native_ids": ["preview-1"]}),
    ):
        conn.execute(
            "INSERT INTO playlist_runs(id,mix,created,state,data) VALUES (?,?,?,?,?)",
            [ident, mix, created, state, json.dumps(data)],
        )
    conn.execute(
        "INSERT INTO playlist_runs(id,mix,created,state,data)"
        " VALUES ('bad','broken',1,'published','not json')"
    )
    conn.execute(
        "INSERT INTO collection_profiles(id,owner_id,name,created) VALUES ('p','owner','P',0)"
    )
    conn.execute(
        "INSERT INTO collection_operations(id,owner_id,library_id,profile_id,request_key,"
        "fingerprint,action,state,query,selected,created) VALUES"
        " ('op','owner','1','p','k','f','save','done','{}','[]',0)"
    )
    # (Schema 52 removed these records: imported playlists keep nothing in a library.)
    upto = next(i for i, (_, name, _) in enumerate(migrations) if name.startswith("0052_"))
    assert apply_migrations(conn, migrations[:upto]) == migrations[upto - 1][0]
    rows = conn.execute(
        "SELECT owner_id,library_id,import_id,song_id FROM collection_imported ORDER BY song_id"
    ).fetchall()
    assert rows == [("owner", "1", "imported", "both"), ("owner", "1", "imported", "new-1")]
    assert conn.execute("SELECT selection FROM collection_operations").fetchone() == ("",)
    for table in ("collection_favorites", "collection_favorites_read"):
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)
    conn.execute("DELETE FROM playlist_owners WHERE id='owner'")
    assert conn.execute("SELECT count(*) FROM collection_imported").fetchone() == (0,)


# --- reproductions ------------------------------------------------------------------------


async def ledger(store: Store) -> None:
    """Shijhon's placeholder ledger for the catalog songs of ``library_rows``: each album a
    release ``demo:<album>``, each song the recording ``demo:t<n>``."""
    albums: dict[str, list[int]] = {}
    for row in library_rows():
        if row["path"].startswith("_shijhon/"):
            albums.setdefault(row["albumId"], []).append(int(row["id"][1:]))
    for album, numbers in albums.items():
        ref = CatalogRef("demo", album)
        release = CatalogRelease(
            ref,
            album.upper(),
            "Glass Orchard",
            ReleaseKind.ALBUM,
            "2020",
            tuple(
                CatalogTrack(
                    CatalogRef("demo", f"t{n}"),
                    f"Song {n}",
                    "Glass Orchard",
                    180000,
                    number=i + 1,
                    album=ref,
                    album_title=album.upper(),
                )
                for i, n in enumerate(numbers)
            ),
        )
        await store.execute(
            "INSERT INTO releases(ref,folder,album_id,title,artist,album_tags,data,created_at)"
            " VALUES (?,?,?,?,'Glass Orchard','{}',?,1)",
            [
                str(ref),
                "_shijhon/" + album,
                album,
                album.upper(),
                json.dumps(release_data(release)),
            ],
        )
        for n in numbers:
            await store.execute(
                "INSERT INTO track_links VALUES (?,?,?,0)", [f"demo:t{n}", f"s{n}", str(ref)]
            )


def requests(store: Store) -> CollectionRequests:
    """The recorder of accepted actions (its queue's ``drain``), without a Navidrome."""
    commits = SimpleNamespace(navidrome=SimpleNamespace(library_id=1))
    return CollectionRequests(commits, None, History(store))  # type: ignore[arg-type]


async def test_a_copy_stays_as_made_when_an_import_comes_later(tmp_path: Path) -> None:
    store, service = await open_library(tmp_path / "custom.db", personal=True)
    try:
        copied = await service.create_profile("one", "Fixed copy", start="library")
        assert await visible(service, profile=copied) == set()
        await credit(service, "one", 1)
        assert await visible(service) == {"s1", "s2", "s3"}
        assert await visible(service, profile=copied) == set()  # only by hand
        row = await store.fetchone("SELECT base_original FROM collection_profiles WHERE id=?",
                                   [copied])  # fmt: skip
        assert row["base_original"] == 0
    finally:
        await store.close()


async def test_a_song_added_by_hand_brings_its_whole_album(tmp_path: Path) -> None:
    store, service = await open_library(tmp_path / "hand.db", personal=True)
    try:
        _, reviewed, applied = await mutate(service, selected=["catalog:s10"])
        assert await visible(service) == {"s10", "s11"}
        assert reviewed["affected"] == 2 and applied["changed"] == 1  # the review counts both
        assert (await levels_of(store))["s11"] == 7  # an album held as an album
        # A song removed by hand stays out: the album may be partial then.
        await mutate(service, selected=["catalog:s11"], action="remove")
        assert await visible(service) == {"s10"}
        # In a custom library too.
        custom = await service.create_profile("one", "Mine", start="empty")
        await mutate(service, profile=custom, selected=["catalog:s4"])
        assert await visible(service, profile=custom) == {"s4", "s5"}
    finally:
        await store.close()


async def test_a_favorite_read_from_navidrome_keeps_its_song_while_it_lasts(
    tmp_path: Path,
) -> None:
    store, service = await open_library(tmp_path / "favorite.db", personal=True)
    try:
        await ledger(store)
        learning = Reasons(store, "1", None, lambda _: False)  # type: ignore[arg-type]
        told: list[bool] = []
        learning.learned = lambda: told.append(True)

        async def starred() -> set[tuple[str, str]]:
            return {("song", "s4"), ("album", "a3"), ("artist", "r5")}

        async def none() -> set[tuple[str, str]]:
            return set()

        await learning._read("one", full(starred))
        assert told == [True]
        await requests(store).drain()
        assert await visible(service) == {"s4", "s6", "s7"}
        # Taken back: out again (the plays recorded stay activity only).
        await learning._read("one", full(none))
        assert await visible(service) == set()
        # Read again, a favorite already recorded is not kept again.
        await learning._read("one", full(starred))
        await learning._read("one", full(starred))
        assert (await store.fetchone("SELECT count(*) n FROM collection_pending"))["n"] <= 3
    finally:
        await store.close()


async def test_a_hand_removal_wins_over_an_own_import(tmp_path: Path) -> None:
    store, service = await open_library(tmp_path / "remove.db", personal=True)
    try:
        await credit(service, "one", 1)
        await mutate(service, action="remove", selected=["native:s1"])
        assert await visible(service) == {"s2", "s3"}
    finally:
        await store.close()


async def test_kept_actions_are_recorded_and_a_failed_set_stays_to_try_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, service = await open_library(tmp_path / "kept.db", personal=True)
    try:
        await ledger(store)
        async with store.transaction() as db:
            items = [("songId", "s4"), ("albumId", "a5"), ("songId", "s1"), ("id", "unknown")]
            await queue_pending(db, "one", "1", items)
        recorder = requests(store)
        record = recorder.history.record_catalog

        async def failing(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("transient")

        monkeypatch.setattr(recorder.history, "record_catalog", failing)
        await recorder.drain()
        rows = await store.fetchall("SELECT attempts,next_at FROM collection_pending")
        # The two that record nothing went; the others wait about a minute.
        assert len(rows) == 2 and {r["attempts"] for r in rows} == {1}
        assert all(r["next_at"] > time.time() + 30 for r in rows)
        assert await recorded(store) == set()
        monkeypatch.setattr(recorder.history, "record_catalog", record)
        await recorder.drain()  # not due yet
        assert (await store.fetchone("SELECT count(*) n FROM collection_pending"))["n"] == 2
        await store.execute("UPDATE collection_pending SET next_at=0")  # a minute later
        await recorder.drain()
        assert not await store.fetchone("SELECT 1 FROM collection_pending")
        # The songs' and the album's recordings, as activity (which keeps nothing in the
        # library); the original records nothing.
        assert await recorded(store) == {"s4", "s10", "s11"}
        assert await visible(service) == set()
    finally:
        await store.close()


async def test_an_app_action_on_more_than_500_songs_is_kept_and_recorded(tmp_path: Path) -> None:
    """An accepted playlist of more songs than one request confirms is
    not dropped. Its distinct songs are kept and recorded from the ledger; the same song
    many times is one song, confirmed with the request."""
    store, _service = await open_library(tmp_path / "large.db", personal=True)
    try:
        await ledger(store)
        recorder = requests(store)
        accepted = LibraryAnswer(
            200,
            [(b"content-type", b"application/json")],
            json.dumps({"subsonic-response": {"status": "ok"}}).encode(),
        )

        async def answer(*args: Any) -> LibraryAnswer:
            return accepted

        recorder._answer = answer  # type: ignore[method-assign]
        principal = Principal("one", "listener", False, frozenset({1}))
        caller = AsyncMock(return_value=object())
        context = SimpleNamespace(head=False, kept={"shijhon.principal": principal}, caller=caller)
        songs = [f"native-{n}" for n in range(600)] + ["s4", "s10"]
        call = RestCall.build(
            "createPlaylist",
            "GET",
            b"/rest/createPlaylist",
            urlencode([("name", "Large"), *(("songId", song) for song in songs)]).encode(),
            [],
            None,
        )
        await recorder(call, context, None)  # type: ignore[arg-type]
        assert (await store.fetchone("SELECT count(*) n FROM collection_pending"))["n"] == 602
        await recorder.drain()
        assert not await store.fetchone("SELECT 1 FROM collection_pending")
        assert await recorded(store) == {"s4", "s10"}
    finally:
        await store.close()


# --- more reproductions ---------------------------------------------------------------


async def act(recorder: CollectionRequests, method: str, pairs: list[tuple[str, str]]) -> None:
    """An app's ``method`` request Navidrome accepted, as the recorder sees it."""

    async def accepted(*args: Any) -> LibraryAnswer:
        return LibraryAnswer(
            200,
            [(b"content-type", b"application/json")],
            b'{"subsonic-response":{"status":"ok"}}',
        )

    recorder._answer = accepted  # type: ignore[method-assign]
    principal = Principal("one", "listener", False, frozenset({1}))
    caller = AsyncMock(return_value=object())
    context = SimpleNamespace(head=False, kept={"shijhon.principal": principal}, caller=caller)
    call = RestCall.build(
        method, "POST", ("/rest/" + method).encode(), urlencode(pairs).encode(), [], None
    )
    await recorder(call, context, None)  # type: ignore[arg-type]


async def test_a_large_playlist_update_and_a_failed_confirmation_are_kept(
    tmp_path: Path,
) -> None:
    """Songs added to a playlist (``songIdToAdd``) and a played
    song (``mediaId``) are kept under the queue's own names, not dropped."""
    store, _service = await open_library(tmp_path / "update.db", personal=True)
    try:
        await ledger(store)
        recorder = requests(store)
        adding = [("songIdToAdd", f"native-{n}") for n in range(500)] + [("songIdToAdd", "s4")]
        await act(recorder, "updatePlaylist", [("playlistId", "list"), *adding])
        await recorder.drain()
        assert await recorded(store) == {"s4"}
        recorder._verify = AsyncMock(side_effect=TimeoutError)  # type: ignore[method-assign]
        await act(recorder, "reportPlayback", [("mediaId", "s10"), ("state", "playing")])
        await recorder.drain()
        assert await recorded(store) == {"s4", "s10"}
        # A play is recorded with its time ("Recently played").
        row = await store.fetchone(
            "SELECT played_at FROM collection_history WHERE track_key='catalog:s10'"
        )
        assert row["played_at"] > time.time() - 60
    finally:
        await store.close()


async def test_a_scrobble_is_recorded_at_the_time_it_says(tmp_path: Path) -> None:
    """An app's offline listens arrive later: each scrobble's own time is the play's (also
    for several songs and times in one request), not when it arrived; a time ahead of the
    clock, or none, is the arrival. Kept to record later, the times are kept too."""
    from shijhon.views.collection_requests import _play_times

    store, _service = await open_library(tmp_path / "scrobbles.db", personal=True)
    try:
        await ledger(store)
        recorder = requests(store)
        recorder._verify = AsyncMock(return_value=True)  # type: ignore[method-assign]
        now = time.time()
        old, older = now - 95 * 86400, now - 120 * 86400
        await act(recorder, "scrobble", [("id", "s10"), ("time", str(int(old * 1000)))])

        async def played_at(key: str) -> float:
            row = await store.fetchone(
                "SELECT played_at FROM collection_history WHERE track_key=?", [key]
            )
            return float(row["played_at"])

        assert abs(await played_at("catalog:s10") - old) < 1
        pairs = [("id", "s4"), ("id", "s8"), ("id", "s4")]
        times = [("time", str(int(t * 1000))) for t in (older, now - 86400, old)]
        await act(recorder, "scrobble", [*pairs, *times])
        assert abs(await played_at("catalog:s4") - old) < 1  # the later of its two
        assert abs(await played_at("catalog:s8") - (now - 86400)) < 1
        # Kept to record later: the times go with the items.
        recorder._verify = AsyncMock(side_effect=TimeoutError)  # type: ignore[method-assign]
        await act(recorder, "scrobble", [("id", "s9"), ("time", str(int(older * 1000)))])
        await recorder.drain()
        assert abs(await played_at("catalog:s9") - older) < 1
    finally:
        await store.close()
    call = RestCall.build(
        "scrobble", "GET", b"/rest/scrobble",
        urlencode([("id", "a"), ("time", str(int((time.time() + 86400) * 1000)))]).encode(),
        [], None,
    )  # fmt: skip
    assert _play_times(call)["a"] <= time.time()  # ahead of the clock: now
    call = RestCall.build("scrobble", "GET", b"/rest/scrobble", b"id=a&id=b", [], None)
    assert set(_play_times(call)) == {"a", "b"}


async def test_a_newer_play_kept_while_the_queue_drains_is_not_lost(tmp_path: Path) -> None:
    """The drain consumes each kept item as the queue has it in its own write: a newer play
    kept to the same item after the drain listed it is recorded, not deleted unread."""
    store, _service = await open_library(tmp_path / "race.db", personal=True)
    try:
        await ledger(store)
        recorder = requests(store)
        earlier, newer = time.time() - 3600, time.time()
        async with store.transaction() as db:
            await queue_pending(db, "one", "1", [("id", "s10")], played={"s10": earlier})
        listed = await recorder._tracks([("id", "s10")])  # (what a drain would see first)
        assert listed
        async with store.transaction() as db:  # a newer play of it meanwhile
            await queue_pending(db, "one", "1", [("id", "s10")], played={"s10": newer})
        await recorder._record_kept("one", [("id", "s10")])
        row = await store.fetchone(
            "SELECT played_at FROM collection_history WHERE track_key='catalog:s10'"
        )
        assert abs(float(row["played_at"]) - newer) < 1
        assert not await store.fetchone("SELECT 1 FROM collection_pending")
    finally:
        await store.close()


async def test_a_failing_item_waits_and_comes_back_without_holding_up_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An item that keeps failing is tried again later, at growing
    intervals up to an hour, never given up; a start of Shijhon or the same action again
    makes it due at once; the items beside it are recorded meanwhile."""
    store, _service = await open_library(tmp_path / "retry.db", personal=True)
    try:
        await ledger(store)
        recorder = requests(store)
        record = recorder.history.record_catalog

        async def failing_s4(actor: Any, library: str, tracks: Any, **kwargs: Any) -> None:
            if any(t.ref.id == "t4" for t in tracks):
                raise RuntimeError("temporary")
            await record(actor, library, tracks, **kwargs)

        monkeypatch.setattr(recorder.history, "record_catalog", failing_s4)
        await recorder._queue("one", [("songId", "s4"), ("songId", "s10")])
        for _ in range(30):
            await store.execute("UPDATE collection_pending SET next_at=0")  # time passes
            await recorder.drain()
        assert await recorded(store) == {"s10"}  # its neighbor
        row = await store.fetchone("SELECT attempts,next_at FROM collection_pending")
        assert row["attempts"] == 30
        assert time.time() + 3000 < row["next_at"] <= time.time() + 3600  # an hour at most
        await recorder.drain()  # not due: not tried
        assert (await store.fetchone("SELECT attempts FROM collection_pending"))["attempts"] == 30
        monkeypatch.setattr(recorder.history, "record_catalog", record)
        # The same action again makes it due, and it is recorded.
        await recorder._queue("one", [("songId", "s4")])
        await recorder.drain()
        assert await recorded(store) == {"s4", "s10"}
        assert not await store.fetchone("SELECT 1 FROM collection_pending")
        # A start makes a waiting item due once more.
        monkeypatch.setattr(recorder.history, "record_catalog", failing_s4)
        await store.execute("DELETE FROM collection_history WHERE track_key='catalog:s4'")
        await recorder._queue("one", [("songId", "s4")])
        await recorder.drain()
        assert (await store.fetchone("SELECT next_at FROM collection_pending"))["next_at"] > 0
        monkeypatch.setattr(recorder.history, "record_catalog", record)
        started = requests(store)
        with anyio.move_on_after(1):
            await started.run()
        assert not await store.fetchone("SELECT 1 FROM collection_pending")
    finally:
        await store.close()


async def test_every_new_favorite_of_a_large_read_is_kept(tmp_path: Path) -> None:
    """A read of more than 10,000 new favorites keeps every one to
    record, not the first 10,000 (the next read no longer sees them as new)."""
    store, service = await open_library(tmp_path / "many.db", personal=True)
    try:
        await ledger(store)
        learning = Reasons(store, "1", None, lambda _: False)  # type: ignore[arg-type]

        async def starred() -> set[tuple[str, str]]:
            return {("song", f"a{n:05}") for n in range(10_000)} | {("song", "s4")}

        await learning._read("one", full(starred))
        assert (await store.fetchone("SELECT count(*) n FROM collection_pending"))["n"] == 10_001
        await requests(store).drain()
        await learning._read("one", full(starred))
        await requests(store).drain()
        assert await visible(service) == {"s4"}
        assert await recorded(store) == {"s4"}
    finally:
        await store.close()


def test_the_upgrade_keeps_every_custom_library_s_songs_also_after_undo() -> None:
    """A custom library holds after the upgrade exactly what it
    held before - with and without the import base, with explicit choices, with choices an
    Undo left empty (NULL), for two accounts."""
    conn, migrations = schema23()
    conn.execute("INSERT INTO collection_library_policy VALUES ('1','personal',1,NULL)")
    conn.execute("INSERT INTO collection_index VALUES ('1','g','ready',16,1,'')")
    for owner in ("one", "two"):
        for base in (0, 1):
            conn.execute(
                "INSERT INTO collection_profiles(id,owner_id,kind,name,base_original,created)"
                " VALUES (?,?,'custom',?,?,0)",
                [owner + str(base), owner, "copy" + str(base), base],
            )
    for n in range(16):
        key = f"song:{n}"
        conn.execute(
            "INSERT INTO collection_tracks(library_id,track_key,song_id,release_key,album_id,"
            "artist_id,title,album,artist,search_text,original,generation,indexed_at)"
            " VALUES ('1',?,?,'rel',?,'artist','Title','Album','Artist','title',?,'g',0)",
            [key, f"s{n}", f"a{n // 4}", n % 3 == 0],
        )
        if n % 2 == 0:  # imports (and links) of one account or the other
            conn.execute(
                "INSERT INTO collection_originals VALUES (?,'1',?,?,0)",
                ["one" if n % 4 == 0 else "two", key, "link:import" if n % 3 else "receipt:x"],
            )
    for owner in ("one", "two"):
        for base in (0, 1):
            for n, saved in ((1, 1), (2, 0), (3, None), (6, 0), (9, 1)):
                conn.execute(
                    "INSERT INTO collection_membership VALUES (?,?,'1',?,?,2,'prior')",
                    [owner, owner + str(base), f"song:{n}", saved],
                )

    def before(owner: str, profile: str) -> set[str]:
        rows = conn.execute(
            "SELECT t.song_id FROM collection_tracks t"
            " JOIN collection_profiles p ON p.id=? AND p.owner_id=?"
            " LEFT JOIN collection_membership m ON m.owner_id=p.owner_id AND m.profile_id=p.id"
            " AND m.library_id=t.library_id AND m.track_key=t.track_key"
            " LEFT JOIN collection_originals o ON o.owner_id=p.owner_id"
            " AND o.library_id=t.library_id AND o.track_key=t.track_key"
            " WHERE t.present=1 AND COALESCE(m.saved,((t.original=1 AND o.owner_id IS NOT NULL)"
            " OR coalesce(o.provenance_id,'') GLOB 'link:*')*p.base_original)=1",
            [profile, owner],
        )
        return {r[0] for r in rows}

    held = {(o, o + str(b)): before(o, o + str(b)) for o in ("one", "two") for b in (0, 1)}
    assert held[("one", "one0")] == {"s1", "s9"}  # s3: chosen, then undone - out
    assert apply_migrations(conn, migrations) == migrations[-1][0]
    for (owner, profile), songs in held.items():
        rule = predicate(owner, "1", profile_id=profile, song_expression="t.song_id")
        found = conn.execute("SELECT song_id FROM collection_tracks t WHERE " + rule.sql,
                             rule.params)  # fmt: skip
        assert {r[0] for r in found} == songs, profile
    custom = "SELECT sum(base_original) FROM collection_profiles WHERE kind='custom'"
    assert conn.execute(custom).fetchone() == (0,)
    revisions = conn.execute(
        "SELECT DISTINCT revision,last_operation FROM collection_membership"
        " WHERE track_key='song:3'"
    ).fetchall()
    assert revisions == [(2, "prior")]  # the choice's history kept


def schema23(path: Path | str = ":memory:") -> tuple[sqlite3.Connection, list[Any]]:
    migrations = load_migrations(
        Path(__file__).parents[2] / "src" / "shijhon" / "store" / "migrations"
    )
    before = next(i for i, (_, name, _) in enumerate(migrations) if name.startswith("0024_"))
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA foreign_keys=ON")
    assert apply_migrations(conn, migrations[:before]) == 23
    return conn, migrations


def operation(conn: sqlite3.Connection, ident: str, action: str, selection: str, at: float,
              items: list[tuple[str, int | None, int]], owner: str = "owner") -> None:  # fmt: skip
    """A change done before the upgrade, in the profile All and Shijhon library shared."""
    conn.execute(
        "INSERT INTO collection_operations(id,owner_id,library_id,profile_id,request_key,"
        "fingerprint,action,state,query,selected,created,approved_at,selection)"
        " VALUES (?,?,'1',?,?,'f',?,'done','{}','[]',?,?,?)",
        [ident, owner, default_profile_id(owner), "k-" + ident, action, at, at, selection],
    )
    for key, before, after in items:
        conn.execute(
            "INSERT INTO collection_operation_items(operation_id,track_key,before_saved,"
            "before_revision,after_revision,processed) VALUES (?,?,?,?,?,1)",
            [ident, key, before, after - 1, after],
        )


async def test_the_upgrade_maps_choices_classifies_history_and_carries_albums_over(
    tmp_path: Path,
) -> None:
    """Migration 0024 on a database like the owner's (schema 23). Hand-enabled catalog songs
    become Shijhon library's own additions. A removal stays in the library its change was
    made in; one no change tells about (it hid the song from both) is in both, and an inert
    removal of an own import leaves All. The changes made in Shijhon library move there, and
    Undo of an older change reverts its choices wherever they are now. The active library
    carries over, recorded rows are told apart (activity or a choice), favorites read before
    are kept to record, and the catalog albums no record explains are carried over - not
    completions of owned albums, not albums an account's record explains - into no
    account's library: the owner's command gives them to one account."""
    conn, migrations = schema23(tmp_path / "upgrade.db")
    now = time.time()
    run = conn.execute
    run("INSERT INTO collection_library_policy VALUES ('1','legacy_shared',1,NULL)")
    run("INSERT INTO collection_index VALUES ('1','g','ready',9,?,'')", [now])
    # Albums: o1 owned (s1) completed by a fill (s2); c1 played before anything was
    # recorded; c2 played since (recorded); c3 hand-enabled; c4 a favorite album.
    tracks = [
        ("native:s1", "s1", "native:o1", "o1", 1),
        ("catalog:t2", "s2", "fill", "o1", 0),
        ("catalog:t3", "s3", "rel-c1", "c1", 0),
        ("catalog:t4", "s4", "rel-c2", "c2", 0),
        ("catalog:t5", "s5", "rel-c3", "c3", 0),
        ("catalog:t6", "s6", "rel-c3", "c3", 0),
        ("catalog:t7", "s7", "rel-c4", "c4", 0),
    ]
    for key, ident, release, album, original in tracks:
        run(
            "INSERT INTO collection_tracks(library_id,track_key,song_id,release_key,album_id,"
            "artist_id,title,album,artist,search_text,original,generation,indexed_at)"
            " VALUES ('1',?,?,?,?,'r','t','a','r','t',?,'g',0)",
            [key, ident, release, album, original],
        )
        if not original:
            alias = "catalog:" + key[8:]
            run("INSERT INTO collection_track_aliases VALUES ('1',?,?)", [alias, key])
    for release, album, owned in (
        ("fill", "o1", "o1"),
        ("rel-c1", "c1", None),
        ("rel-c2", "c2", None),
        ("rel-c3", "c3", None),
        ("rel-c4", "c4", None),
    ):
        run(
            "INSERT INTO releases(ref,folder,album_id,owned_album_id,title,artist,album_tags,"
            "data,created_at) VALUES (?,?,?,?,'t','a','{}','{}',0)",
            [release, release, album, owned],
        )
    for key, ident, release, _album, original in tracks:
        if not original:
            run("INSERT INTO track_links VALUES (?,?,?,0)", [key[8:], ident, release])
    owner = "owner"
    all_id, shijhon_id = default_profile_id(owner), old_profile_id(owner, "shijhon")
    run(
        "INSERT INTO collection_profiles(id,owner_id,kind,name,created)"
        " VALUES (?,?,'builtin','All',0)",
        [all_id, owner],
    )
    run("INSERT INTO collection_preferences VALUES (?,'shijhon',0)", [owner])
    # Changes in the shared profile: t5 enabled in Shijhon library, t6 removed there, t3
    # removed in All, t7 removed by a change from before the libraries named themselves,
    # the own import s1 removed with no change recorded.
    operation(conn, "save", "save", "shijhon", now - 50, [("catalog:t5", None, 1)])
    operation(conn, "rm-shijhon", "remove", "shijhon", now - 45, [("catalog:t6", None, 1)])
    operation(conn, "rm-all", "remove", "all", now - 44, [("catalog:t3", None, 1)])
    operation(conn, "rm-old", "remove", "", now - 43, [("catalog:t7", None, 1)])
    for key, saved, change in (
        ("catalog:t5", 1, "save"),
        ("catalog:t6", 0, "rm-shijhon"),
        ("catalog:t3", 0, "rm-all"),
        ("catalog:t7", 0, "rm-old"),
        ("native:s1", 0, ""),
    ):
        run(
            "INSERT INTO collection_membership VALUES (?,?,'1',?,?,1,?)",
            [owner, all_id, key, saved, change],
        )
    # History: the 0016 backfill (0), the Save's own row (after approval), a play.
    for key, at in (("catalog:t6", 0), ("catalog:t5", now - 40), ("catalog:t4", now - 60)):
        run(
            "INSERT INTO collection_history(owner_id,library_id,track_key,added_at)"
            " VALUES (?,'1',?,?)",
            [owner, key, at],
        )
    run("INSERT INTO collection_favorites VALUES ('fan','1','album','c4')")
    upto = next(i for i, (_, name, _) in enumerate(migrations) if name.startswith("0052_"))
    assert apply_migrations(conn, migrations[:upto]) == 51
    dump = list(conn.iterdump())
    assert apply_migrations(conn, migrations[:upto]) == 51  # nothing again
    assert list(conn.iterdump()) == dump
    activity = dict(run("SELECT track_key,activity FROM collection_history").fetchall())
    assert activity == {"catalog:t6": 0, "catalog:t5": 0, "catalog:t4": 1}

    def membership() -> dict[tuple[str, str], int | None]:
        return {
            (str(r[0]).split("-")[0], r[1]): r[2]
            for r in run("SELECT profile_id,track_key,saved FROM collection_membership")
        }

    assert membership() == {
        ("shijhon", "catalog:t5"): 1,
        ("shijhon", "catalog:t6"): 0,
        ("default", "catalog:t3"): 0,
        ("default", "catalog:t7"): 0,
        ("shijhon", "catalog:t7"): 0,
        ("shijhon", "native:s1"): 0,
    }
    profiles = dict(run("SELECT id,profile_id FROM collection_operations").fetchall())
    assert profiles == {"save": shijhon_id, "rm-shijhon": shijhon_id, "rm-all": all_id,
                        "rm-old": all_id}  # fmt: skip
    assert run("SELECT active_profile_id FROM collection_preferences").fetchone() == ("shijhon",)
    assert run("SELECT release_ref FROM collection_carryover").fetchall() == [("rel-c1",)]
    assert run("SELECT * FROM collection_carryover_owner").fetchall() == []  # nobody's yet
    assert run("SELECT owner_id,param,item FROM collection_pending").fetchall() == [
        ("fan", "albumId", "c4")
    ]

    conn.close()
    # Schema 52 then makes Your library of the libraries (``test_upgrade_0052.py``): the
    # account used Shijhon library, so its choices win (also its removal of the own
    # import s1); the play adds nothing now, and what Shijhon library showed besides goes
    # to "Earlier additions".
    store = await Store.open(tmp_path / "upgrade.db")
    try:
        service = Collection(store, FakeAccess([]))
        songs = ["s1", "s2", "s4", "s5", "s6"]
        assert await service.visible_song_ids(owner, "1", songs) == {"s2", "s5"}
        earlier = await store.fetchone(
            "SELECT id FROM collection_profiles WHERE owner_id=? AND name='Earlier additions'",
            [owner],
        )
        assert await service.visible_song_ids(
            owner, "1", ["s3", "s4", "s5", "s6"], profile_id=earlier["id"]
        ) == {"s4"}
        # Undo of the older change reverts its removal in Your library.
        undo = await finish(service, await service.undo(owner, "rm-old"), owner)
        assert undo["state"] == "done" and undo["changed"] == 1 and undo["skipped"] == 0
        rows = await store.fetchall(
            "SELECT profile_id,saved FROM collection_membership WHERE track_key='catalog:t7'"
        )
        assert {r["profile_id"]: r["saved"] for r in rows} == {library_profile_id(owner): None}
    finally:
        await store.close()


def test_the_upgrade_keeps_a_removal_made_in_shijhon_library() -> None:
    """A song played, saved and then removed in Shijhon
    library, with Shijhon library in use, stays removed after the upgrade."""
    conn, migrations = schema23()
    profile = default_profile_id("one")
    conn.execute("INSERT INTO collection_library_policy VALUES ('1','personal',1,NULL)")
    conn.execute("INSERT INTO collection_index VALUES ('1','g','ready',2,1,'')")
    conn.execute(
        "INSERT INTO collection_profiles(id,owner_id,kind,name,created)"
        " VALUES (?,'one','builtin','All',0)",
        [profile],
    )
    conn.execute("INSERT INTO collection_preferences VALUES ('one','shijhon',0)")
    for n, saved in ((1, 0), (2, 1)):
        conn.execute(
            "INSERT INTO collection_tracks(library_id,track_key,song_id,release_key,album_id,"
            "artist_id,title,album,artist,search_text,original,generation,indexed_at)"
            " VALUES ('1',?,?,'test:album','album','artist','Song','Album','Artist','song',0,"
            "'g',0)",
            [f"catalog:s{n}", f"s{n}"],
        )
        conn.execute(
            "INSERT INTO collection_membership VALUES ('one',?,'1',?,?,?,?)",
            [profile, f"catalog:s{n}", saved, 2 if n == 1 else 1, "remove" if n == 1 else "save"],
        )
    # Played at 5, saved at 7, removed in Shijhon library at 10.
    conn.execute("INSERT INTO collection_history VALUES ('one','1','catalog:s1',5,'{}')")
    conn.execute("INSERT INTO collection_history VALUES ('one','1','catalog:s2',8,'{}')")
    saved = [("catalog:s1", None, 1), ("catalog:s2", None, 1)]
    operation(conn, "save", "save", "shijhon", 7, saved, owner="one")
    operation(conn, "remove", "remove", "shijhon", 10, [("catalog:s1", 1, 2)], owner="one")
    assert apply_migrations(conn, migrations) == migrations[-1][0]
    pred = predicate("one", "1", profile_id="library", song_expression="t.song_id")
    found = conn.execute("SELECT song_id FROM collection_tracks t WHERE " + pred.sql, pred.params)
    assert {r[0] for r in found} == {"s2"}


def test_an_early_installation_reaches_the_new_schema() -> None:
    migrations = load_migrations(
        Path(__file__).parents[2] / "src" / "shijhon" / "store" / "migrations"
    )
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.execute("PRAGMA foreign_keys=ON")
    assert apply_migrations(conn, migrations[:2]) == 2
    conn.execute(
        "INSERT INTO releases(ref,folder,album_id,title,artist,album_tags,data,created_at)"
        " VALUES ('rel','rel','al','t','a','{}','{}',0)"
    )
    assert apply_migrations(conn, migrations) == migrations[-1][0]
    assert conn.execute("SELECT release_ref FROM collection_carryover").fetchall() == [("rel",)]
    assert conn.execute("SELECT * FROM collection_carryover_owner").fetchall() == []


# --- learning favorites and imports ------------------------------------------------------


class Navidrome:
    """Answers getStarred2 with ``starred``; ``hold``: the answer waits for ``release``."""

    library_answer = None

    def __init__(self) -> None:
        self.starred: dict[str, list[dict[str, str]]] = {"song": [], "album": []}
        self.asked: list[tuple[bytes, list[tuple[str, str]]]] = []
        self.forms: list[tuple[str, list[tuple[str, str]]]] = []  # (method, form fields)
        self.status = 200
        self.hold = False
        self.release = anyio.Event()
        self.waiting = anyio.Event()

    async def send(self, method: str, path: bytes, query: bytes, *rest: Any) -> httpx.Response:
        self.asked.append((path, parse_qsl(query.decode())))
        self.forms.append((method, parse_qsl((rest[1] or b"").decode())))
        if self.hold:
            self.waiting.set()
            await self.release.wait()
        return httpx.Response(
            self.status, headers={"content-type": "text/xml"}, content=starred_xml(self.starred)
        )


def starred_xml(starred: dict[str, list[dict[str, Any]]]) -> bytes:
    """Navidrome's XML answer to getStarred2: its artists first, then albums and songs."""
    parts = []
    for kind in ("artist", "album", "song"):
        for item in starred.get(kind, []):
            attributes = " ".join(
                f'{k}="{escape(str(v))}"' for k, v in item.items() if k != "roles"
            )
            roles = "".join(f"<roles>{r}</roles>" for r in item.get("roles", []))
            parts.append(f"<{kind} {attributes}>{roles}</{kind}>")
    return (
        '<subsonic-response xmlns="http://subsonic.org/restapi" status="ok" version="1.16.1">'
        "<starred2>" + "".join(parts) + "</starred2></subsonic-response>"
    ).encode()


def request(name: str = "getAlbumList2", *params: tuple[str, str]) -> RestCall:
    query = [
        ("u", "listener"),
        ("t", "token"),
        ("s", "salt"),
        ("v", "1.16.1"),
        ("c", "app"),
        ("f", "xml"),
        ("type", "newest"),
        ("musicFolderId", "1"),
        *params,
    ]
    return RestCall.build(
        name, "GET", b"/rest/" + name.encode(), urlencode(query).encode(), [], None
    )


def star(name: str, *params: tuple[str, str]) -> RestCall:
    return RestCall.build(
        name, "GET", b"/rest/" + name.encode(), urlencode(params).encode(), [], None
    )


ONE = Principal("one", "listener", False, frozenset({1}))


class Spawner:
    """Starts background work in a task group; ``ended``: one event per work started."""

    def __init__(self, group: anyio.abc.TaskGroup) -> None:
        self.group, self.ended = group, list[anyio.Event]()

    def __call__(self, work: Any) -> bool:
        ended = anyio.Event()
        self.ended.append(ended)

        async def run() -> None:
            try:
                await work()
            finally:
                ended.set()

        self.group.start_soon(run)
        return True


async def favorites(store: Store, owner: str = "one") -> set[tuple[str, str]]:
    rows = await store.fetchall(
        "SELECT kind,item_id FROM collection_favorites WHERE owner_id=?", [owner]
    )
    return {(r["kind"], r["item_id"]) for r in rows}


@pytest.fixture
async def learning(tmp_path: Path) -> Any:
    store, service = await open_library(tmp_path / "learning.db")
    try:
        yield store, service
    finally:
        await store.close()


async def test_accepted_stars_and_unstars_change_favorites_at_once(learning: Any) -> None:
    store, service = learning
    reasons = Reasons(store, "1", Navidrome(), lambda work: False)
    await reasons.favorited("one", star("star", ("id", "s4"), ("id", "a3"), ("albumId", "a5")))
    assert await favorites(store) == {("song", "s4"), ("album", "a3"), ("album", "a5")}
    assert await visible(service) == {"s1", "s2", "s3", "s4", "s6", "s7", "s10", "s11"}
    # A favorited artist is recorded (the artists list shows it); it keeps no song.
    await reasons.favorited("one", star("star", ("artistId", "r5"), ("id", "")))
    await reasons.favorited("one", star("getSong", ("id", "s8")))
    assert len(await favorites(store)) == 4
    assert ("artist", "r5") in await favorites(store)
    await reasons.favorited("one", star("unstar", ("id", "s4"), ("albumId", "a3")))
    assert await favorites(store) == {("album", "a5"), ("artist", "r5")}
    await reasons.favorited("one", star("unstar", ("id", "a5")))  # an ID of any kind
    await reasons.favorited("one", star("unstar", ("artistId", "r5")))
    assert await favorites(store) == set()
    await reasons.favorited("two", star("star", ("id", "s8")))
    assert await favorites(store, "two") == {("song", "s8")}
    assert await visible(service) == {"s1", "s2", "s3"}


async def test_the_first_read_is_waited_for_and_later_ones_are_due_by_interval(
    learning: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, service = learning
    navidrome = Navidrome()
    navidrome.starred = {"song": [{"id": "s4"}, {"id": "s8"}], "album": [{"id": "a3"}]}
    await favorite(store, "one", "song", "s10")  # no longer a favorite in Navidrome
    async with anyio.create_task_group() as group:
        spawn = Spawner(group)

        reasons = Reasons(store, "1", navidrome, spawn, interval=1000)
        await reasons.due(ONE, request())
        # Waited for: the answer already counts.
        assert await favorites(store) == {("song", "s4"), ("song", "s8"), ("album", "a3")}
        assert await visible(service) == {"s1", "s2", "s3", "s4", "s6", "s7", "s8"}
        [(path, params)] = navidrome.asked
        assert path == b"/rest/getStarred2"
        assert sorted(params) == sorted(
            [
                ("u", "listener"),
                ("t", "token"),
                ("s", "salt"),
                ("v", "1.16.1"),
                ("c", "app"),
                ("f", "xml"),
                ("musicFolderId", "1"),
            ]
        )
        assert await store.fetchone("SELECT 1 FROM collection_favorites_read")
        await reasons.due(ONE, request())  # within the interval: no read
        assert reasons.reads == 1
        # A later read runs beside the request: it does not wait for Navidrome.
        later = Reasons(store, "1", navidrome, spawn, interval=0)
        navidrome.hold, navidrome.starred = True, {"song": [{"id": "s10"}], "album": []}
        await later.due(ONE, request())
        await navidrome.waiting.wait()
        assert await favorites(store) == {("song", "s4"), ("song", "s8"), ("album", "a3")}
        navidrome.release.set()
        with anyio.fail_after(5):
            await spawn.ended[-1].wait()
        assert await favorites(store) == {("song", "s10")}


class Streaming:
    """Answers getStarred2 with ``parts`` as they come (an exception among them breaks the
    answer there); ``taken``: how many bytes of it were read."""

    library_answer = None

    def __init__(self, *parts: bytes | Exception) -> None:
        self.parts, self.taken = parts, 0
        self.asked: list[tuple[bytes, list[tuple[str, str]]]] = []

    async def send(self, method: str, path: bytes, query: bytes, *rest: Any) -> httpx.Response:
        self.asked.append((path, parse_qsl(query.decode())))

        async def body() -> Any:
            for part in self.parts:
                if isinstance(part, Exception):
                    raise part
                self.taken += len(part)
                yield part

        return httpx.Response(200, headers={"content-type": "text/xml"}, content=body())


START = b'<subsonic-response xmlns="http://subsonic.org/restapi" status="ok"><starred2>'
END = b"</starred2></subsonic-response>"
ARTIST = (
    b'<artist id="r2" name="Newly Starred" sortName="newly starred"'
    b' starred="2024-01-02T03:04:05.5+01:00" coverArt="ar-r2" artistImageUrl="http://h/i">'
    b"<roles>maincredit</roles><roles>artist</roles></artist>"
)


async def read_answer(store: Store, *parts: bytes | Exception) -> Streaming:
    """One read of an app's request, answered with ``parts``; it may fail."""
    navidrome = Streaming(*parts)
    reasons = Reasons(store, "1", navidrome, lambda work: False)  # type: ignore[arg-type]
    call = reasons_module._read_call(request(), "1")
    # As an admitted read runs: a failure is logged and tried again later.
    await reasons._run("one", lambda: reasons._getstarred(call), anyio.Event())
    return navidrome


async def test_an_app_read_counts_its_artists_wherever_they_come(learning: Any) -> None:
    """The artists come after 40 MB of song favorites here (more than the native read's
    20,000): the whole answer counts, artists with Navidrome's entries of them, and an
    artist unstarred at Navidrome goes. The read asks for the library's music folder
    with the request's own credentials."""
    store, _service = learning
    await favorite(store, "one", "artist", "r1")  # unstarred at Navidrome since
    big = "x" * 2_000
    songs = [f'<song id="t{n}" title="{big}"></song>'.encode() for n in range(20_001)]
    navidrome = await read_answer(store, START, *songs, ARTIST, END)
    assert navidrome.taken > 40_000_000
    kept = await favorites(store)
    assert ("artist", "r2") in kept and ("song", "t20000") in kept
    assert ("artist", "r1") not in kept
    entry = await store.fetchone("SELECT entry FROM collection_artist_stars WHERE artist_id='r2'")
    assert json.loads(entry["entry"]) == {
        "name": "Newly Starred",
        "sortName": "newly starred",
        "starred": "2024-01-02T03:04:05.5+01:00",
        "coverArt": "ar-r2",
        "roles": ["artist", "maincredit"],
    }
    assert await store.fetchone("SELECT 1 FROM collection_favorites_read")
    [(path, params)] = navidrome.asked
    assert path == b"/rest/getStarred2"
    assert sorted(params) == sorted(
        [
            ("u", "listener"),
            ("t", "token"),
            ("s", "salt"),
            ("v", "1.16.1"),
            ("c", "app"),
            ("f", "xml"),
            ("musicFolderId", "1"),
        ]
    )
    # The artist's entry changes with Navidrome's; an artist taken back goes with it.
    await read_answer(store, START, ARTIST.replace(b"Newly Starred", b"Renamed"), END)
    entry = await store.fetchone("SELECT entry FROM collection_artist_stars WHERE artist_id='r2'")
    assert json.loads(entry["entry"])["name"] == "Renamed"
    await read_answer(store, START, END)
    assert await favorites(store) == set()
    assert not await store.fetchone("SELECT 1 FROM collection_artist_stars")


@pytest.mark.parametrize(
    "answer",
    [
        [START, ARTIST.replace(b'id="r2"', b'id="r3"'), b'<song id="u1"></song>'],  # cut off
        [START, b'<song id="u1"></song>', httpx.ReadError("the answer broke off")],
        [START, ARTIST.replace(b'id="r2" ', b""), END],  # an artist without an ID
        [START.replace(b'"ok"', b'"failed"'), END],
        [b'<subsonic-response xmlns="http://subsonic.org/restapi" status="ok"/>'],
        [b'<!DOCTYPE x [<!ENTITY e "r3">]>', START, b'<artist id="&e;"/>', END],
        [START, b"<song id='u1'></song>", END, b"<subsonic-response/>"],
    ],
)
async def test_an_answer_that_is_not_whole_changes_nothing(
    learning: Any, answer: list[bytes | Exception]
) -> None:
    store, _service = learning
    await favorite(store, "one", "artist", "r2")
    await favorite(store, "one", "song", "s4")
    await read_answer(store, START, ARTIST, END)
    before = await favorites(store)
    await read_answer(store, *answer)
    assert await favorites(store) == before == {("artist", "r2")}
    assert await store.fetchone("SELECT 1 FROM collection_artist_stars WHERE artist_id='r2'")


async def test_elements_of_other_namespaces_are_no_favorites(learning: Any) -> None:
    store, _service = learning
    other = b'<x:song xmlns:x="urn:other" id="u9"/>'
    await read_answer(store, START, other, b'<song id="u1"/>', END)
    assert await favorites(store) == {("song", "u1")}
    # The older form, without a namespace, is Navidrome's too.
    await read_answer(store, b'<subsonic-response status="ok"><starred2>', ARTIST, END)
    assert await favorites(store) == {("artist", "r2")}


async def test_the_website_reads_the_same_favorites_with_its_own_sign_in(learning: Any) -> None:
    """The native website's (and the Collection page's) read is ``getStarred2`` of the
    library's folder too, with the account's verified native sign-in: the artists come
    with it."""
    store, _service = learning
    navidrome = Navidrome()
    navidrome.starred = {"artist": [{"id": "r2", "name": "Fan"}], "song": [{"id": "s4"}]}
    reasons = Reasons(store, "1", navidrome, lambda work: False)  # type: ignore[arg-type]

    async def sign_in() -> tuple[str, str]:
        return "listener", "header.payload.signature"

    await reasons._run("one", reasons.native(sign_in), anyio.Event())
    assert await favorites(store) == {("artist", "r2"), ("song", "s4")}
    assert await store.fetchone("SELECT 1 FROM collection_artist_stars WHERE artist_id='r2'")
    # A form: the token is in no request line (nor any log of one).
    [(path, query)] = navidrome.asked
    assert path == b"/rest/getStarred2" and query == []
    [(method, form)] = navidrome.forms
    assert method == "POST"
    assert dict(form) == {
        "u": "listener",
        "jwt": "header.payload.signature",
        "v": "1.16.1",
        "c": "shijhon",
        "f": "xml",
        "musicFolderId": "1",
    }


async def test_an_artist_starred_through_shijhon_is_read_in_the_background(
    learning: Any,
) -> None:
    """It counts at once; a read with the star's credentials fetches its entry, and no
    request waits for it. An unknown ID (an artist credited on no song, say) is read
    too; a song's star is not."""
    store, _service = learning
    navidrome = Navidrome()
    navidrome.starred = {"artist": [{"id": "r5", "name": "Fan"}, {"id": "r9", "name": "Far"}]}
    async with anyio.create_task_group() as group:
        spawn = Spawner(group)
        reasons = Reasons(store, "1", navidrome, spawn, interval=1000)
        await store.execute("INSERT INTO collection_favorites_read VALUES ('one','1',1)")
        reasons._due["one"] = time.monotonic() + 1000
        await reasons.favorited("one", star("star", ("id", "s4"), ("u", "listener")))
        assert reasons.reads == 0 and not spawn.ended
        navidrome.hold = True
        await reasons.favorited("one", star("star", ("artistId", "r5"), ("u", "listener")))
        assert ("artist", "r5") in await favorites(store)  # at once
        await navidrome.waiting.wait()
        with anyio.fail_after(1):  # a request meanwhile does not wait for the read
            await reasons.due(ONE, request())
        navidrome.release.set()
        with anyio.fail_after(5):
            await spawn.ended[-1].wait()
        assert await store.fetchone("SELECT 1 FROM collection_artist_stars WHERE artist_id='r5'")
        [(_, params)] = navidrome.asked
        assert ("u", "listener") in params and ("musicFolderId", "1") in params
        navidrome.hold = False
        await reasons.favorited("one", star("star", ("id", "r9")))
        with anyio.fail_after(5):
            await spawn.ended[-1].wait()
        assert reasons.reads == 2
        assert await store.fetchone("SELECT 1 FROM collection_artist_stars WHERE artist_id='r9'")


async def test_a_star_s_read_and_its_retry_never_make_a_request_wait(learning: Any) -> None:
    """Also for an account never read yet: a star starts a read, an unstar interrupts it,
    and the next request starts the retry beside it, not waiting for it."""
    store, _service = learning
    navidrome = Navidrome()
    navidrome.hold = True
    async with anyio.create_task_group() as group:
        spawn = Spawner(group)
        reasons = Reasons(store, "1", navidrome, spawn, interval=1000)
        await reasons.favorited("one", star("star", ("id", "unknown-artist")))
        await navidrome.waiting.wait()
        await reasons.favorited("one", star("unstar", ("id", "unknown-artist")))
        held, navidrome.release, navidrome.waiting = navidrome.release, anyio.Event(), anyio.Event()
        held.set()
        with anyio.fail_after(5):
            await spawn.ended[-1].wait()
        assert not await store.fetchone("SELECT 1 FROM collection_favorites_read")
        with anyio.fail_after(1):  # the retry runs beside the request
            await reasons.due(ONE, request())
        await navidrome.waiting.wait()
        assert reasons.reads == 2
        navidrome.release.set()
        with anyio.fail_after(5):
            await spawn.ended[-1].wait()
        assert await store.fetchone("SELECT 1 FROM collection_favorites_read")
        # Once read, a first-read wait no longer applies anyway; nothing else changed.
        assert "one" not in reasons._detached


async def test_a_removed_account_s_artist_entries_go(
    learning: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only on Navidrome's own word that the account is gone; one it could not answer for
    stays."""
    store, _service = learning
    monkeypatch.setattr(reasons_module, "FORGET_SECONDS", 0.01)
    for owner in ("gone", "here", "unknown"):
        await favorite(store, owner, "artist", "r2")
        await favorite(store, owner, "song", "s4")
        await store.execute(
            "INSERT INTO collection_artist_stars VALUES (?,'1','r2','{\"name\":\"Fan\"}')",
            [owner],
        )
    asked: list[str] = []

    async def removed(owner: str) -> bool:
        asked.append(owner)
        if owner == "unknown":
            raise RuntimeError("Navidrome could not say")
        return owner == "gone"

    reasons = Reasons(store, "1", None, lambda work: False)  # type: ignore[arg-type]
    with anyio.move_on_after(2):
        while len(asked) < 3:
            await anyio.sleep(0.01)
            with anyio.move_on_after(0.1):
                await reasons.forget_removed(removed)
    rows = await store.fetchall("SELECT owner_id FROM collection_artist_stars ORDER BY 1")
    assert [r["owner_id"] for r in rows] == ["here", "unknown"]
    assert await favorites(store, "gone") == {("song", "s4")}
    assert ("artist", "r2") in await favorites(store, "unknown")


async def test_a_failed_read_is_tried_again_soon_and_counts_nothing(
    learning: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _service = learning
    monkeypatch.setattr(reasons_module, "RETRY_SECONDS", 0.0)
    navidrome = Navidrome()
    navidrome.status = 500
    await favorite(store, "one", "song", "s4")
    async with anyio.create_task_group() as group:
        spawn = Spawner(group)

        reasons = Reasons(store, "1", navidrome, spawn, interval=1000)
        await reasons.due(ONE, request())
        assert reasons.reads == 1 and await favorites(store) == {("song", "s4")}
        assert not await store.fetchone("SELECT 1 FROM collection_favorites_read")
        navidrome.status = 200
        await reasons.due(ONE, request())  # retried at once (RETRY_SECONDS), waited for
        assert reasons.reads == 2 and await favorites(store) == set()
        await reasons.due(ONE, request())
        assert reasons.reads == 2  # then at the interval again


async def test_a_star_during_a_read_is_not_overwritten_by_it(learning: Any) -> None:
    store, _service = learning
    navidrome = Navidrome()
    navidrome.hold = True
    navidrome.starred = {"song": [{"id": "s4"}], "album": []}  # read before the star
    async with anyio.create_task_group() as group:
        spawn = Spawner(group)

        reasons = Reasons(store, "1", navidrome, spawn, interval=1000, first_wait=0)
        await reasons.due(ONE, request())
        await navidrome.waiting.wait()
        await reasons.favorited("one", star("star", ("id", "s10")))
        navidrome.release.set()
        with anyio.fail_after(5):
            await spawn.ended[-1].wait()
        # The read began before the star: it is not applied, and it is due again at the
        # next request.
        assert await favorites(store) == {("song", "s10")}
        assert not await store.fetchone("SELECT 1 FROM collection_favorites_read")
        assert "one" not in reasons._due


async def test_a_stalled_read_of_favorites_ends_on_time_and_is_tried_again(
    learning: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read whose answer never comes ends at its deadline - its
    credentials with it - and the account is read again later."""
    store, _service = learning
    monkeypatch.setattr(reasons_module, "RETRY_SECONDS", 0.0)
    navidrome = Navidrome()
    navidrome.hold = True  # Navidrome never answers
    async with anyio.create_task_group() as group:
        spawn = Spawner(group)
        reasons = Reasons(store, "1", navidrome, spawn, interval=1000, first_wait=0.05)
        reasons.read_seconds = 0.2
        await reasons.due(ONE, request())  # the first read is waited for, briefly
        assert "one" in reasons._running
        with anyio.fail_after(5):
            await spawn.ended[-1].wait()
        assert "one" not in reasons._running
        navidrome.hold, navidrome.starred = False, {"song": [{"id": "s4"}], "album": []}
        await reasons.due(ONE, request())
        with anyio.fail_after(5):
            await spawn.ended[-1].wait()
    assert await favorites(store) == {("song", "s4")} and reasons.reads == 2


async def test_reads_of_favorites_are_admitted_and_run_a_few_at_a_time(learning: Any) -> None:
    """Many accounts at once - a bounded number of reads is admitted, and
    only a few ask Navidrome at the same time; the others are read later."""
    store, _service = learning
    navidrome = Navidrome()
    navidrome.hold = True
    async with anyio.create_task_group() as group:
        spawn = Spawner(group)
        reasons = Reasons(store, "1", navidrome, spawn, first_wait=0)
        accounts = [
            Principal(f"u{n}", f"user{n}", False, frozenset({1}))
            for n in range(reasons_module.WAITING + 5)
        ]
        for account in accounts:
            await reasons.due(account, request())
        await anyio.sleep(0.1)
        assert len(reasons._running) == reasons_module.WAITING
        assert len(navidrome.asked) == reasons_module.READS_AT_ONCE
        navidrome.release.set()
        with anyio.fail_after(5):
            for ended in spawn.ended:
                await ended.wait()
        assert not reasons._running and reasons.reads == reasons_module.WAITING
        later = accounts[-1]
        await reasons.due(later, request())  # not admitted before: read at a later request
        with anyio.fail_after(5):
            await spawn.ended[-1].wait()
        assert reasons.reads == reasons_module.WAITING + 1


async def test_admission_holds_for_many_accounts_arriving_at_once(learning: Any) -> None:
    """Requests of many accounts at the same moment are admitted
    up to the limit - the reservation is made before anything is awaited."""
    store, _service = learning
    navidrome = Navidrome()
    navidrome.hold = True
    async with anyio.create_task_group() as group:
        spawn = Spawner(group)
        reasons = Reasons(store, "1", navidrome, spawn, first_wait=0)
        accounts = [Principal(f"u{n}", f"user{n}", False, frozenset({1})) for n in range(64)]
        async with anyio.create_task_group() as callers:
            for account in accounts:
                callers.start_soon(reasons.due, account, request())
        await anyio.sleep(0.1)
        assert len(spawn.ended) == len(reasons._running) == reasons_module.WAITING
        navidrome.release.set()
        with anyio.fail_after(5):
            for ended in spawn.ended:
                await ended.wait()
    assert reasons.reads == reasons_module.WAITING and not reasons._running


async def test_a_reservation_goes_when_its_read_cannot_begin(
    learning: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _service = learning
    navidrome = Navidrome()
    async with anyio.create_task_group() as group:
        spawn = Spawner(group)
        reasons = Reasons(store, "1", navidrome, spawn, first_wait=0)
        fetchone = store.fetchone

        async def failing(*args: Any) -> Any:
            raise sqlite3.OperationalError("synthetic")

        monkeypatch.setattr(store, "fetchone", failing)
        with pytest.raises(sqlite3.OperationalError):
            await reasons.due(ONE, request())
        assert not reasons._running and "one" not in reasons._due
        monkeypatch.setattr(store, "fetchone", fetchone)
        await reasons.due(ONE, request())  # the next request reads it
        with anyio.fail_after(5):
            await spawn.ended[-1].wait()
    assert reasons.reads == 1


@pytest.mark.parametrize("action", ["star", "unstar", "setRating", "scrobble", "reportPlayback"])
@pytest.mark.parametrize("accepted", [False, True])
async def test_annotation_writes_invalidate_owned_rows_only_after_native_acceptance(
    tmp_path, action, accepted
):
    store = await Store.open(tmp_path / "annotation.db")
    try:
        recorder = requests(store)
        recorder.query_index = SimpleNamespace(
            annotations_changed=AsyncMock(), invalidate=AsyncMock()
        )
        recorder._tracks = AsyncMock(return_value=[])  # owned music has no catalog activity
        call = RestCall.build(
            action,
            "GET",
            b"/rest/action",
            b"id=owned&rating=0&state=stopped&mediaId=owned",
            [],
            None,
        )
        principal = Principal("one", "Listener", False, frozenset({1}))
        ctx = SimpleNamespace(
            head=False,
            caller=AsyncMock(return_value=object()),
            kept={"shijhon.principal": principal},
        )
        body = {"subsonic-response": {"status": "ok" if accepted else "failed"}}
        recorder._answer = AsyncMock(
            return_value=LibraryAnswer(
                200, [(b"content-type", b"application/json")], json.dumps(body).encode()
            )
        )
        recorder._play_count = AsyncMock(side_effect=[0, 1])
        await recorder(call, ctx, None)
        recorder._answer.assert_awaited_once_with(call, None)
        changed = recorder.query_index.annotations_changed
        if accepted and action in ("star", "unstar", "setRating"):
            changed.assert_awaited_once_with("one", every=True)
        elif accepted and action in ("scrobble", "reportPlayback"):
            changed.assert_awaited_once_with("one")  # playback keeps other views warm
        else:
            changed.assert_not_awaited()
        recorder.query_index.invalidate.assert_not_awaited()
    finally:
        await store.close()


@pytest.mark.parametrize(
    "action,params,counts",
    [
        ("scrobble", "submission=false", []),
        ("reportPlayback", "state=starting", []),
        ("reportPlayback", "state=playing", []),
        ("reportPlayback", "state=paused", []),
        ("reportPlayback", "state=stopped&ignoreScrobble=true", []),
        ("reportPlayback", "state=stopped", [2, 2]),
        ("reportPlayback", "state=stopped", [None]),
        ("reportPlayback", "state=stopped", [2, None]),
    ],
)
async def test_now_playing_and_reports_without_a_recorded_play_leave_queries_alone(
    tmp_path, action, params, counts
):
    store = await Store.open(tmp_path / "annotation.db")
    try:
        recorder = requests(store)
        recorder.query_index = SimpleNamespace(
            annotations_changed=AsyncMock(), invalidate=AsyncMock()
        )
        recorder._tracks = AsyncMock(return_value=[])
        recorder._play_count = AsyncMock(side_effect=counts)
        recorder._answer = AsyncMock(
            return_value=LibraryAnswer(
                200,
                [(b"content-type", b"application/json")],
                b'{"subsonic-response":{"status":"ok"}}',
            )
        )
        call = RestCall.build(
            action, "GET", b"/rest/action", ("id=owned&mediaId=owned&" + params).encode(), [], None
        )
        ctx = SimpleNamespace(
            head=False,
            caller=AsyncMock(return_value=object()),
            kept={"shijhon.principal": Principal("one", "Listener", False, frozenset({1}))},
        )
        await recorder(call, ctx, None)
        recorder.query_index.annotations_changed.assert_not_awaited()
        recorder.query_index.invalidate.assert_not_awaited()
    finally:
        await store.close()


async def test_stopped_playback_checks_counts_for_the_forwarded_native_recording(tmp_path):
    from shijhon.proxy.app import Forward

    store = await Store.open(tmp_path / "annotation.db")
    try:
        recorder = requests(store)
        recorder.query_index = SimpleNamespace(
            annotations_changed=AsyncMock(), invalidate=AsyncMock()
        )
        original = RestCall.build(
            "reportPlayback",
            "GET",
            b"/rest/reportPlayback",
            b"mediaId=sh.tr.demo.invented&state=stopped",
            [],
            None,
        )
        native = RestCall.build(
            "reportPlayback",
            "GET",
            b"/rest/reportPlayback",
            b"mediaId=owned&state=stopped",
            [],
            None,
        )
        forwarded = Forward(native)
        recorder._attribute = AsyncMock(return_value=forwarded)
        recorder._play_count = AsyncMock(side_effect=[0, 1])
        recorder._answer = AsyncMock(
            return_value=LibraryAnswer(
                200,
                [(b"content-type", b"application/json")],
                b'{"subsonic-response":{"status":"ok"}}',
            )
        )
        ctx = SimpleNamespace(
            head=False,
            caller=AsyncMock(return_value=object()),
            kept={"shijhon.principal": Principal("one", "Listener", False, frozenset({1}))},
        )
        await recorder(original, ctx, forwarded)
        assert [args.args[0] for args in recorder._play_count.await_args_list] == [native, native]
        recorder.query_index.annotations_changed.assert_awaited_once_with("one")
    finally:
        await store.close()


async def test_favorites_read_again_change_only_what_changed(tmp_path: Path) -> None:
    """They are read every few minutes and decide the account's library: the same ones leave
    its kept selection standing."""
    store = await Store.open(tmp_path / "state.db")
    try:
        reasons = Reasons(store, "1", None, lambda _: False)  # type: ignore[arg-type]

        async def favorites() -> list[tuple[str, str]]:
            rows = await store.fetchall(
                "SELECT kind,item_id FROM collection_favorites WHERE owner_id='one' ORDER BY 1,2"
            )
            return [(str(r["kind"]), str(r["item_id"])) for r in rows]

        async def counted() -> int:
            row = await store.fetchone(
                "SELECT revision FROM collection_revisions WHERE scope='owner:one'"
            )
            return int(row["revision"]) if row else 0

        def reading(*rows: tuple[str, str]) -> Any:
            async def starred() -> set[tuple[str, str]]:
                return set(rows)

            return full(starred)

        await reasons._read("one", reading(("album", "a1"), ("song", "s1")))
        before = await counted()
        assert await favorites() == [("album", "a1"), ("song", "s1")]
        await reasons._read("one", reading(("album", "a1"), ("song", "s1")))
        assert await counted() == before
        await reasons._read("one", reading(("album", "a1"), ("song", "s2")))
        assert await favorites() == [("album", "a1"), ("song", "s2")]
        assert await counted() == before + 2
    finally:
        await store.close()


async def test_recently_played_lists_the_last_played_first(legacy: Any) -> None:
    store, service = legacy
    now = time.time()
    await played(store, "one", "s10", at=now - 3600)
    await played(store, "one", "s8", at=now - 60)
    await played(store, "one", "s9", at=now - 7200)

    async def order(scope: str, sort: str = "artist") -> list[str]:
        query = Query(view="played", scope=scope, pool="personal", sort=sort)  # type: ignore[arg-type]
        listing = await service.browse("one", "1", query, profile_id="library")
        assert all("last_played" not in row for row in listing["rows"])
        return [row["item_key"] for row in listing["rows"]]

    # Not alphabetical (Glass Orchard's songs 8 and 9, then Paper Field's 10).
    assert await order("song") == ["catalog:s8", "catalog:s10", "catalog:s9"]
    assert await order("song", "title") == await order("song", "liked") == await order("song")
    albums = await order("album")
    assert len(albums) == 2 and albums[0] != albums[1]
    first = await store.fetchone(
        "SELECT album_id FROM collection_tracks WHERE track_key='catalog:s8'"
    )
    assert albums[0] == first["album_id"]


async def test_most_played_and_liked_first(legacy: Any) -> None:
    """Earlier additions' sort: a group's songs played and its favorites (a favorite song
    counts 2, the album 4, the artist 2), ties to the latest play, then the artist order."""
    store, service = legacy  # one favorited the song s4 (album a2) and the album a3
    now = time.time()
    await played(store, "one", "s2", at=now - 100)  # a1: 1
    await played(store, "one", "s8", "s9", at=now - 50)  # a4: 2, played
    await favorite(store, "one", "artist", "r5")  # a5: 2 + s10 played: 3
    await played(store, "one", "s10", at=now - 500)
    await played(store, "two", "s4", "s5", "s6", at=now)  # another account's plays count not

    async def albums(sort: str, scope: str = "album") -> list[str]:
        query = Query(view="all", scope=scope, pool="server", sort=sort)  # type: ignore[arg-type]
        listing = await service.browse("one", "1", query, profile_id="library")
        assert all("liked" not in row and "last_played" not in row for row in listing["rows"])
        return [row["item_key"] for row in listing["rows"]]

    ids = {
        str(r["song_id"]): str(r["album_id"])
        for r in await store.fetchall("SELECT song_id,album_id FROM collection_tracks")
    }
    assert await albums("liked") == [ids["s6"], ids["s10"], ids["s8"], ids["s4"], ids["s2"]]
    assert await albums("artist") == [ids["s2"], ids["s4"], ids["s6"], ids["s8"], ids["s10"]]
    # Songs: each counts its album's and artist's favorites too.
    songs = await albums("liked", "song")
    assert songs == [f"catalog:s{n}" for n in (6, 7, 10, 4, 11, 8, 9, 2)] + [
        "native:s1",
        "catalog:s3",
        "catalog:s5",
    ]

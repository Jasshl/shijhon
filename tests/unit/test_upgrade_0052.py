"""Migration 0052 on a schema 51 database: one built-in library, Your library, replaces
Original imported library, Shijhon library and All. Hand choices carry over (where the
libraries disagree, the one the apps used decides), Your library is made of its reasons,
what the apps showed besides goes to "Earlier additions" (only when there is some),
accounts on a removed library use Your library and custom libraries stay in use."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest

from shijhon.collection.policy import library_profile_id, predicate
from shijhon.store import apply_migrations
from tests.unit.upgrades import at_schema, old_profile_id

# Album A: imported files (i1, i2). Catalog albums C1..C8, two songs each (cN1, cN2).
ALBUMS = {"A": ["i1", "i2"]} | {f"C{n}": [f"c{n}1", f"c{n}2"] for n in range(1, 9)}


def key(song: str) -> str:
    return "k:" + song


def schema51(path: Path, *, upgrade: bool = True) -> sqlite3.Connection:
    conn, migrations = at_schema(51, path)
    run = conn.execute
    now = time.time()
    run("INSERT INTO collection_library_policy VALUES ('1','personal',1,NULL)")
    run("INSERT INTO collection_index VALUES ('1','g','ready',18,?,'')", [now])
    for album, songs in ALBUMS.items():
        for song in songs:
            run(
                "INSERT INTO collection_tracks(library_id,track_key,song_id,release_key,"
                "album_id,artist_id,title,album,artist,search_text,original,generation,"
                "indexed_at) VALUES ('1',?,?,?,?,'ar-' || ?,'t',?,'Glass Orchard','t',?,'g',0)",
                [key(song), song, "rel-" + album, album, album, album, int(album == "A")],
            )

    def profile(owner: str, selection: str) -> str:
        ident = old_profile_id(owner, selection)
        run(
            "INSERT INTO collection_profiles(id,owner_id,kind,name,created)"
            " VALUES (?,?,'builtin',?,0)",
            [ident, owner, ident],
        )
        return ident

    def choose(owner: str, selection: str, song: str, saved: int, op: str = "") -> None:
        run(
            "INSERT INTO collection_membership VALUES (?,?,'1',?,?,3,?)",
            [owner, old_profile_id(owner, selection), key(song), saved, op],
        )

    # "ora" used Original imported library: its imports (A), a catalog song it added
    # there by hand (c11) and an import it took out (i2).
    run("INSERT INTO collection_preferences VALUES ('ora','original',0)")
    for song in ("i1", "i2"):
        run("INSERT INTO collection_originals VALUES ('ora','1',?,'receipt',?)", [key(song), now])
    profile("ora", "original")
    choose("ora", "original", "c11", 1)
    choose("ora", "original", "i2", 0)
    # "shi" used Shijhon library: a play (C2 whole there), a song it took out (c22) and an
    # album it added by hand (c31), with the change that added it.
    run("INSERT INTO collection_preferences VALUES ('shi','shijhon',0)")
    run(
        "INSERT INTO collection_history(owner_id,library_id,track_key,added_at,activity)"
        " VALUES ('shi','1',?,?,1)",
        [key("c21"), now],
    )
    shijhon = profile("shi", "shijhon")
    run(
        "INSERT INTO collection_operations(id,owner_id,library_id,profile_id,request_key,"
        "fingerprint,action,state,query,selected,created,approved_at,selection)"
        " VALUES ('op-shi','shi','1',?,'k','f','save','done','{}','[]',?,?,'shijhon')",
        [shijhon, now, now],
    )
    run(
        "INSERT INTO collection_operation_items(operation_id,track_key,before_saved,"
        "before_revision,after_revision,processed) VALUES ('op-shi',?,NULL,2,3,1)",
        [key("c31")],
    )
    choose("shi", "shijhon", "c22", 0)
    choose("shi", "shijhon", "c31", 1, "op-shi")
    # "all" used All. The libraries disagree on c41 (added in All, taken out of Shijhon
    # library: All showed it) and on c51 (taken out of All, added in Original imported
    # library: All did not show it, but the rest of its album). A favorite song (c61)
    # brought its whole album into All; Your library keeps the song.
    run("INSERT INTO collection_preferences VALUES ('all','all',0)")
    for selection in ("all", "original", "shijhon"):
        profile("all", selection)
    choose("all", "all", "c41", 1)
    choose("all", "shijhon", "c41", 0)
    choose("all", "all", "c51", 0)
    choose("all", "original", "c51", 1)
    run("INSERT INTO collection_favorites VALUES ('all','1','song','c61')")
    # "cus" used a custom library; a play brought C8 into its All. Its other custom
    # library has the built-in library's new name.
    run("INSERT INTO collection_preferences VALUES ('cus','mine',0)")
    profile("cus", "all")
    for ident, name in (("mine", "Mine"), ("taken", "Your library")):
        run(
            "INSERT INTO collection_profiles(id,owner_id,kind,name,base_original,created)"
            " VALUES (?,'cus','custom',?,0,0)",
            [ident, name],
        )
    run("INSERT INTO collection_membership VALUES ('cus','mine','1',?,1,1,'')", [key("c71")])
    run(
        "INSERT INTO collection_history(owner_id,library_id,track_key,added_at,activity)"
        " VALUES ('cus','1',?,?,1)",
        [key("c81"), now],
    )
    # "new" chose nothing yet: no library of its own until its first use.
    run("INSERT INTO collection_preferences VALUES ('new','all',0)")
    if upgrade:
        assert apply_migrations(conn, migrations) == migrations[-1][0]
    return conn


def shown(conn: sqlite3.Connection, owner: str, profile: str | None = None) -> set[str]:
    rule = predicate(owner, "1", profile_id=profile, song_expression="t.song_id")
    sql = "SELECT song_id FROM collection_tracks t WHERE " + rule.sql  # noqa: S608
    rows = conn.execute(sql, rule.params)
    return {r[0] for r in rows}


def earlier(conn: sqlite3.Connection, owner: str) -> str | None:
    row = conn.execute(
        "SELECT id FROM collection_profiles WHERE owner_id=? AND name='Earlier additions'",
        [owner],
    ).fetchone()
    return row[0] if row else None


def test_your_library_is_made_from_the_hand_choices_and_reasons(tmp_path: Path) -> None:
    conn = schema51(tmp_path / "upgrade.db")
    active = dict(conn.execute("SELECT owner_id,active_profile_id FROM collection_preferences"))
    assert active == {"ora": "library", "shi": "library", "all": "library", "cus": "mine",
                      "new": "library"}  # fmt: skip
    lists = {r[0] for r in conn.execute("SELECT DISTINCT album_list FROM collection_preferences")}
    assert lists == {"whole"}
    # Original imported library's choices: its imports less the one taken out, and the
    # album it added a song of. What it showed, Your library shows: no Earlier additions.
    assert shown(conn, "ora") == {"i1", "c11", "c12"}
    assert earlier(conn, "ora") is None
    # Shijhon library's: the album it added (the change and its Undo move along); the
    # played album stays out and goes to Earlier additions, less the song taken out.
    assert shown(conn, "shi") == {"c31", "c32"}
    assert conn.execute(
        "SELECT profile_id,selection FROM collection_operations WHERE id='op-shi'"
    ).fetchone() == (library_profile_id("shi"), "library")
    assert conn.execute(
        "SELECT revision,last_operation FROM collection_membership WHERE owner_id='shi'"
        " AND profile_id=? AND track_key=?",
        [library_profile_id("shi"), key("c31")],
    ).fetchone() == (3, "op-shi")
    assert shown(conn, "shi", earlier(conn, "shi")) == {"c21"}
    # All's: where the libraries disagreed, All decided (c41 in, c51 out); the favorite
    # keeps its song. Earlier additions holds what any of the three showed besides: c51
    # (Original imported library had it), the rest of C5, and the favorite's album, which
    # leaves the Albums list while its song stays.
    assert shown(conn, "all") == {"c41", "c42", "c61"}
    assert shown(conn, "all", earlier(conn, "all")) == {"c51", "c52", "c61", "c62"}
    hand = conn.execute(
        "SELECT reason,item FROM collection_reasons WHERE owner_id='all' ORDER BY item"
    ).fetchall()
    assert hand == [("favorite_song", "c61"), ("hand", key("c41"))]
    # A custom library stays in use and as it was; Earlier additions holds what its All
    # showed; a custom library named as the built-in one is renamed.
    assert shown(conn, "cus") == shown(conn, "cus", "mine") == {"c71", "c72"}
    assert shown(conn, "cus", "library") == set()
    assert shown(conn, "cus", earlier(conn, "cus")) == {"c81", "c82"}
    assert conn.execute(
        "SELECT earlier FROM collection_profiles WHERE id=?", [earlier(conn, "cus")]
    ).fetchone() == (1,)
    names = {
        r[0] for r in conn.execute("SELECT name FROM collection_profiles WHERE owner_id='cus'")
    }
    assert names == {
        "Mine",
        "Your library (custom)",
        "Earlier additions",
        library_profile_id("cus"),
    }
    # Nothing of an account with no records: no library of its own yet, nothing earlier.
    assert conn.execute("SELECT 1 FROM collection_profiles WHERE owner_id='new'").fetchone() is None
    assert shown(conn, "new") == set()
    # The removed libraries are gone.
    old = conn.execute(
        "SELECT count(*) FROM collection_profiles WHERE id GLOB 'default-*'"
        " OR id GLOB 'original-*' OR id GLOB 'shijhon-*'"
    ).fetchone()
    assert old == (0,)
    assert conn.execute(
        "SELECT count(*) FROM collection_membership WHERE profile_id GLOB 'default-*'"
        " OR profile_id GLOB 'original-*' OR profile_id GLOB 'shijhon-*'"
    ).fetchone() == (0,)


def test_a_second_run_changes_nothing(tmp_path: Path) -> None:
    conn = schema51(tmp_path / "upgrade.db")
    _, migrations = at_schema(51)
    dump = list(conn.iterdump())
    assert apply_migrations(conn, migrations) == migrations[-1][0]
    assert list(conn.iterdump()) == dump


def test_a_failed_upgrade_changes_nothing_and_can_run_again(tmp_path: Path) -> None:
    conn = schema51(tmp_path / "upgrade.db", upgrade=False)
    _, migrations = at_schema(51)
    conn.execute("CREATE TABLE collection_reasons (x)")  # (0052 cannot create its own)
    before = list(conn.iterdump())
    with pytest.raises(RuntimeError, match="0052"):
        apply_migrations(conn, migrations)
    assert conn.execute("PRAGMA user_version").fetchone() == (51,)
    assert list(conn.iterdump()) == before
    conn.execute("DROP TABLE collection_reasons")
    assert apply_migrations(conn, migrations) == migrations[-1][0]
    assert shown(conn, "all") == {"c41", "c42", "c61"}


def test_what_the_upgrade_meets_in_older_records(tmp_path: Path) -> None:
    conn = schema51(tmp_path / "upgrade.db", upgrade=False)
    _, migrations = at_schema(51)
    run = conn.execute
    now = time.time()
    # The index is being read again, and two of "shi"'s songs are absent for now; its
    # active library (Shijhon library) and All chose them differently.
    run("UPDATE collection_index SET state='indexing'")
    for song in ("x1", "x2"):
        run(
            "INSERT INTO collection_tracks(library_id,track_key,song_id,release_key,album_id,"
            "artist_id,title,album,artist,search_text,original,present,generation,indexed_at)"
            " VALUES ('1',?,?,'rel-X','X','ar-X','t','X','Glass Orchard','t',0,0,'g',0)",
            [key(song), song],
        )
    shi_all = old_profile_id("shi", "all")
    run(
        "INSERT INTO collection_profiles(id,owner_id,kind,name,created)"
        " VALUES (?,'shi','builtin',?,0)",
        [shi_all, shi_all],
    )
    for song, active, other in (("x1", 1, 0), ("x2", 0, 1)):
        run(
            "INSERT INTO collection_membership VALUES ('shi',?,'1',?,?,3,'')",
            [old_profile_id("shi", "shijhon"), key(song), active],
        )
        run("INSERT INTO collection_membership VALUES ('shi',?,'1',?,?,4,'')",
            [shi_all, key(song), other])  # fmt: skip
    # A change in All with the request key of the one in Shijhon library ("k"), its song
    # chosen only there; one under review in All (not the library its apps used), one
    # under review in Shijhon library.
    for ident, profile_id, request, state in (
        ("op-all", shi_all, "k", "done"),
        ("op-lost", shi_all, "r", "review"),
        ("op-kept", old_profile_id("shi", "shijhon"), "r2", "review"),
    ):
        run(
            "INSERT INTO collection_operations(id,owner_id,library_id,profile_id,request_key,"
            "fingerprint,action,state,query,selected,created,approved_at,selection)"
            " VALUES (?,'shi','1',?,?,'f','save',?,'{}','[]',?,?,'')",
            [ident, profile_id, request, state, now, now],
        )
    run(
        "INSERT INTO collection_operation_items(operation_id,track_key,before_saved,"
        "before_revision,after_revision,processed) VALUES ('op-all',?,NULL,0,5,1)",
        [key("c71")],
    )
    run("INSERT INTO collection_membership VALUES ('shi',?,'1',?,1,5,'op-all')",
        [shi_all, key("c71")])  # fmt: skip
    # A change already keyed as the first distinct key would be ("k@default"), and custom
    # libraries of "shi" named as its Your library's profile (in another case) and as the
    # first name that one would move to.
    run(
        "INSERT INTO collection_operations(id,owner_id,library_id,profile_id,request_key,"
        "fingerprint,action,state,query,selected,created,approved_at,selection)"
        " VALUES ('op-taken','shi','1',?,'k@default','f','save','done','{}','[]',?,?,'')",
        [old_profile_id("shi", "shijhon"), now, now],
    )
    for ident, name in (
        ("same-name", library_profile_id("shi").upper()),
        ("next-name", library_profile_id("shi") + " (custom)"),
    ):
        run(
            "INSERT INTO collection_profiles(id,owner_id,kind,name,base_original,created)"
            " VALUES (?,'shi','custom',?,0,0)",
            [ident, name],
        )
    # "cus" has every first candidate name taken, in other cases and archived too.
    for ident, name, archived in (
        ("arch-1", "your library (CUSTOM)", 1),
        ("taken-2", "Your Library (custom) 2", 0),
        ("arch-e", "EARLIER ADDITIONS", 1),
        ("taken-e2", "Earlier additions 2", 0),
    ):
        run(
            "INSERT INTO collection_profiles(id,owner_id,kind,name,base_original,archived,"
            "created) VALUES (?,'cus','custom',?,0,?,0)",
            [ident, name, archived],
        )
    # "ora"'s explicit adds still listed: one by the release record, one by a match
    # record, one only the library index has (a stale record), and one that failed.
    for release, album in (("demo:rel1", "C2"),):
        run(
            "INSERT INTO releases(ref,folder,album_id,title,artist,album_tags,data,"
            "created_at) VALUES (?,?,?,'t','a','{}','{}',0)",
            [release, release, album],
        )
    run(
        "INSERT INTO album_matches(album_id,scope,outcome,release_ref,checked_at)"
        " VALUES ('C3','demo.us','complete','demo:rel2',0)"
    )
    run("UPDATE collection_tracks SET release_key='demo:rel3' WHERE album_id='C4'")
    items = [
        {"album_id": "sh.al.demo.rel1", "state": "added"},
        {"album_id": "sh.al.demo.rel2", "state": "already_in_library"},
        {"album_id": "sh.al.demo.rel3", "state": "added"},
        {"album_id": "sh.al.demo.rel4", "state": "failed"},
    ]
    run(
        "INSERT INTO library_additions(id,owner,creator,library,request_key,input_hash,items,"
        "state,created,updated) VALUES ('add-1','ora','ora','1','a','h',?,'done',?,?)",
        [json.dumps(items), now, now],
    )
    assert apply_migrations(conn, migrations) == migrations[-1][0]

    # The active library's choice decides, whatever the index has of the song now.
    library = library_profile_id("shi")
    saved = dict(
        conn.execute(
            "SELECT track_key,saved FROM collection_membership WHERE owner_id='shi'"
            " AND profile_id=? AND track_key IN (?,?)",
            [library, key("x1"), key("x2")],
        ).fetchall()
    )
    assert saved == {key("x1"): 1, key("x2"): 0}
    # Both changes keyed "k" move along, made distinct, each with its Undo intact.
    ops = {
        r[0]: r[1:]
        for r in conn.execute(
            "SELECT id,profile_id,request_key,state,error FROM collection_operations"
            " WHERE owner_id='shi'"
        )
    }
    assert ops["op-shi"][:3] == (library, "k@shijhon", "done")
    assert ops["op-all"][:3] == (library, "k@default-2", "done")
    assert ops["op-taken"][:3] == (library, "k@default", "done")
    assert conn.execute(
        "SELECT revision,last_operation FROM collection_membership WHERE owner_id='shi'"
        " AND profile_id=? AND track_key=?",
        [library, key("c71")],
    ).fetchone() == (5, "op-all")
    # The one under review in a library its apps did not use is set aside; the other stays.
    assert ops["op-lost"][2:] == (
        "discarded",
        "The upgrade stopped this change, made in All before Your library replaced it."
        " Make a new change in Your library if you still want it.",
    )
    assert ops["op-kept"][2:] == ("review", "")
    # Your library's profile is there; the custom library named so moved to a free name.
    assert conn.execute(
        "SELECT kind,name FROM collection_profiles WHERE id=?", [library]
    ).fetchone() == ("builtin", library)
    assert conn.execute("SELECT name FROM collection_profiles WHERE id='same-name'").fetchone() == (
        library_profile_id("shi").upper() + " (custom) 2",
    )
    # The first free names, comparing as the table does.
    names = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM collection_profiles WHERE owner_id='cus' AND archived=0"
        )
    }
    assert {"Your library (custom) 3", "Earlier additions 3"} <= names
    # The adds come back with their albums, from whichever record has them.
    adds = conn.execute(
        "SELECT item,album_id,via FROM collection_reasons WHERE owner_id='ora'"
        " AND reason='add' ORDER BY item"
    ).fetchall()
    assert adds == [("demo:rel1", "C2", ""), ("demo:rel2", "C3", ""), ("demo:rel3", "C4", "")]
    assert shown(conn, "ora") == {"i1", "c11", "c12", "c21", "c22", "c31", "c32", "c41", "c42"}


@pytest.mark.anyio
async def test_a_change_set_aside_by_the_upgrade_is_never_applied(tmp_path: Path) -> None:
    """A change approved in a library the apps did not use - applying, or stopped after
    its approval - would overwrite the choice that won: the upgrade sets it aside for good.
    Retry and the worker leave it, and what it recorded stays."""
    path = tmp_path / "upgrade.db"
    conn = schema51(path, upgrade=False)
    _, migrations = at_schema(51)
    now = time.time()
    shi_all = old_profile_id("shi", "all")
    conn.execute(
        "INSERT INTO collection_profiles(id,owner_id,kind,name,created)"
        " VALUES (?,'shi','builtin',?,0)",
        [shi_all, shi_all],
    )
    for ident, state in (("op-applying", "applying"), ("op-stopped", "failed")):
        conn.execute(
            "INSERT INTO collection_operations(id,owner_id,library_id,profile_id,request_key,"
            "fingerprint,action,state,query,selected,created,approved_at,selection,total)"
            " VALUES (?,'shi','1',?,?,'f','remove',?,'{}','[]',?,?,'',1)",
            [ident, shi_all, ident, state, now, now],
        )
        # Its song, at the revision Shijhon library's addition of it has (3).
        conn.execute(
            "INSERT INTO collection_operation_items(operation_id,track_key,before_saved,"
            "before_revision,processed) VALUES (?,?,1,3,0)",
            [ident, key("c31")],
        )
    # A completed Save in All (the choice of c71 that wins: Shijhon library has none)
    # and an Undo of it queued there.
    for ident, action, state, request, source in (
        ("op-save", "save", "done", "s", ""),
        ("op-undo", "undo", "queued", "undo:op-save", "op-save"),
    ):
        conn.execute(
            "INSERT INTO collection_operations(id,owner_id,library_id,profile_id,request_key,"
            "fingerprint,action,state,query,selected,source,created,approved_at,selection,"
            "total,changed) VALUES (?,'shi','1',?,?,?,?,?,'{}','[]',?,?,?,'',1,1)",
            [ident, shi_all, request, request, action, state, source, now, now],
        )
        conn.execute(
            "INSERT INTO collection_operation_items(operation_id,track_key,before_saved,"
            "before_revision,after_revision,processed) VALUES (?,?,NULL,0,5,?)",
            [ident, key("c71"), int(state == "done")],
        )
    conn.execute(
        "INSERT INTO collection_membership VALUES ('shi',?,'1',?,1,5,'op-save')",
        [shi_all, key("c71")],
    )
    assert apply_migrations(conn, migrations) == migrations[-1][0]
    conn.close()

    from shijhon.collection.service import Collection
    from shijhon.store import Store
    from tests.unit.test_collection import FakeAccess

    store = await Store.open(path)
    try:
        service = Collection(store, FakeAccess())
        for ident in ("op-applying", "op-stopped"):
            await service.retry("shi", ident)
        await service.tick()
        states = await store.fetchall(
            "SELECT id,state FROM collection_operations WHERE id IN ('op-applying','op-stopped')"
        )
        assert {r["id"]: r["state"] for r in states} == {
            "op-applying": "discarded",
            "op-stopped": "discarded",
        }
        row = await store.fetchone(
            "SELECT saved,revision,last_operation FROM collection_membership"
            " WHERE owner_id='shi' AND profile_id=? AND track_key=?",
            [library_profile_id("shi"), key("c31")],
        )
        assert tuple(row) == (1, 3, "op-shi")
        items = await store.fetchone(
            "SELECT count(*) AS n FROM collection_operation_items"
            " WHERE operation_id IN ('op-applying','op-stopped')"
        )
        assert items["n"] == 2
        # The queued Undo was set aside with them; Undo asked again is a new attempt.
        assert (await service.operation("shi", "op-undo"))["state"] == "discarded"
        assert (
            await store.fetchone(
                "SELECT saved FROM collection_membership WHERE owner_id='shi' AND profile_id=?"
                " AND track_key=?",
                [library_profile_id("shi"), key("c71")],
            )
        )["saved"] == 1
        fresh = await service.undo("shi", "op-save")
        assert fresh != "op-undo"
        await service.tick()
        assert (await service.operation("shi", fresh))["state"] == "done"
        gone = await store.fetchone(
            "SELECT saved FROM collection_membership WHERE owner_id='shi' AND profile_id=?"
            " AND track_key=?",
            [library_profile_id("shi"), key("c71")],
        )
        assert gone is None or gone["saved"] is None
    finally:
        await store.close()


def test_distinct_request_keys_are_quick_over_a_long_history(tmp_path: Path) -> None:
    """Thousands of changes, a thousand keys shared by two libraries and the first
    distinct keys already taken: every key is distinct after the upgrade, and the upgrade
    stays quick."""
    conn = schema51(tmp_path / "upgrade.db", upgrade=False)
    _, migrations = at_schema(51)
    shi_all, shijhon = old_profile_id("shi", "all"), old_profile_id("shi", "shijhon")
    conn.execute(
        "INSERT INTO collection_profiles(id,owner_id,kind,name,created)"
        " VALUES (?,'shi','builtin',?,0)",
        [shi_all, shi_all],
    )
    rows = []
    for n in range(1500):
        rows.append((f"all-{n}", shi_all, f"k{n}" if n < 1000 else f"only-all-{n}"))
        rows.append((f"shi-{n}", shijhon, f"k{n}" if n < 1000 else f"only-shi-{n}"))
    rows += [("taken-1", shijhon, "k0@default"), ("taken-2", shi_all, "k0@default-2")]
    conn.executemany(
        "INSERT INTO collection_operations(id,owner_id,library_id,profile_id,request_key,"
        "fingerprint,action,state,query,selected,created,selection)"
        " VALUES (?,'shi','1',?,?,'f','save','done','{}','[]',0,'')",
        rows,
    )
    started = time.perf_counter()
    assert apply_migrations(conn, migrations) == migrations[-1][0]
    took = time.perf_counter() - started
    keys = dict(
        conn.execute("SELECT id,request_key FROM collection_operations WHERE owner_id='shi'")
    )
    assert len(set(keys.values())) == len(keys)
    assert keys["all-0"] == "k0@default-3" and keys["shi-0"] == "k0@shijhon"
    assert keys["all-999"] == "k999@default" and keys["shi-1200"] == "only-shi-1200"
    assert keys["taken-1"] == "k0@default"
    assert took < 1, f"the upgrade took {took:.1f} s"  # (0.07 s on the build's Mac)


def test_a_shared_key_with_a_nul_in_it_is_made_distinct_whole(tmp_path: Path) -> None:
    """A stored key may hold any character, NUL too: the distinct key keeps all of it,
    past the taken ones."""
    conn = schema51(tmp_path / "upgrade.db", upgrade=False)
    _, migrations = at_schema(51)
    shi_all, shijhon = old_profile_id("shi", "all"), old_profile_id("shi", "shijhon")
    conn.execute(
        "INSERT INTO collection_profiles(id,owner_id,kind,name,created)"
        " VALUES (?,'shi','builtin',?,0)",
        [shi_all, shi_all],
    )
    key = "x\x00tail"
    conn.executemany(
        "INSERT INTO collection_operations(id,owner_id,library_id,profile_id,request_key,"
        "fingerprint,action,state,query,selected,created,selection)"
        " VALUES (?,'shi','1',?,?,'f','save','done','{}','[]',0,'')",
        [
            ("all", shi_all, key),
            ("shi", shijhon, key),
            ("taken-1", shijhon, key + "@default"),
            ("taken-2", shijhon, key + "@default-2"),
            ("lookalike", shi_all, "x@default"),
        ],
    )
    assert apply_migrations(conn, migrations) == migrations[-1][0]
    keys = dict(
        conn.execute("SELECT id,request_key FROM collection_operations WHERE owner_id='shi'")
    )
    assert keys["all"] == key + "@default-3" and keys["shi"] == key + "@shijhon"
    assert keys["lookalike"] == "x@default"
    assert len(set(keys.values())) == len(keys)

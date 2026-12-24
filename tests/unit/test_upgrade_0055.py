"""A discovery upgrade changes no account's learning choices or playlist schedules."""

from shijhon.store import apply_migrations
from tests.unit.upgrades import at_schema


def test_existing_choices_and_pending_approvals_survive_without_implicit_exclusions():
    db, migrations = at_schema(54)
    db.execute(
        "INSERT INTO playlist_owners (id, username, connection, generation)"
        " VALUES ('owner', 'Listener','{}','v1')"
    )
    db.execute(
        "INSERT INTO playlist_mixes (id,owner,definition,enabled,due,playlist_id)"
        """ VALUES ('mix','owner','{"name":"Past mix"}',1,456,'native')"""
    )
    db.execute(
        "INSERT INTO playlist_runs(id,mix,created,state,data)"
        """ VALUES ('run','mix',123,'preview','{"enable_after":true}')"""
    )
    db.execute(
        "INSERT INTO taste_steering(owner_id,kind,item_id,action,source,created_at)"
        " VALUES ('owner','song','moon','hide','dashboard',1)"
    )
    assert apply_migrations(db, migrations[:55]) == 55
    assert db.execute("SELECT id,enabled,due,playlist_id FROM playlist_mixes").fetchone() == (
        "mix",
        1,
        456,
        "native",
    )
    assert db.execute("SELECT state,data FROM playlist_runs").fetchone() == (
        "preview",
        '{"enable_after":true}',
    )
    assert db.execute("SELECT action,previous FROM taste_steering").fetchone() == ("hide", None)
    for table in ("taste_exclusions", "taste_excluded_songs", "taste_snoozes", "playlist_kept"):
        assert not db.execute(f"SELECT * FROM {table}").fetchall()  # noqa: S608
    assert "collection_recent_plays" in {
        row[1] for row in db.execute("PRAGMA index_list(collection_history)")
    }
    assert not db.execute("PRAGMA foreign_key_check").fetchall()
    db.close()

"""Progress for an existing playlist stays in playlist order after the upgrade."""

from shijhon.store import apply_migrations
from tests.unit.upgrades import at_schema


def test_audio_positions_preserve_preparation():
    db, migrations = at_schema(55)
    db.execute("INSERT INTO audio_owners VALUES ('listener','Listener',NULL,'gen',1)")
    db.execute(
        "INSERT INTO audio_batches(id,owner,generation,library_id,playlist_id,title,snapshot,"
        "created,state) VALUES ('b','listener','gen',1,'p','River','[]',1,'paused')"
    )
    db.executemany(
        "INSERT INTO audio_items(batch,song_id,position,entries,title,artist,state)"
        " VALUES ('b',?,?,1,'Moon','Tide','paused')",
        [("z", 0), ("a", 1)],
    )
    sql = "SELECT * FROM audio_items WHERE batch='b' ORDER BY position LIMIT 50"
    before = db.execute(sql).fetchall()
    assert apply_migrations(db, migrations[:56]) == 56
    assert db.execute(sql).fetchall() == before
    assert any("audio_positions" in r[3] for r in db.execute("EXPLAIN QUERY PLAN " + sql))
    assert not db.execute("PRAGMA foreign_key_check").fetchall()
    db.close()

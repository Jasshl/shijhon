"""An existing failure can be dismissed independently of its retry data."""

from shijhon.store import apply_migrations
from tests.unit.upgrades import at_schema


def test_playlist_failure_notices_follow_attempts_and_leave_runs_untouched():
    db, migrations = at_schema(56)
    db.execute(
        "INSERT INTO playlist_owners(id,username,connection,generation)"
        " VALUES ('listener','Listener','{}','gen')"
    )
    db.executemany(
        "INSERT INTO playlist_mixes(id,owner,definition) VALUES (?,'listener','{}')",
        [("m",), ("other",)],
    )
    db.executemany(
        "INSERT INTO playlist_runs(id,mix,created,state,data,error) VALUES (?,?,?,?,?,?)",
        [
            ("published", "m", 1, "published", "{}", ""),
            ("uncertain", "other", 2, "uncertain", "{}", "Check publication"),
            ("failed", "m", 3, "failed", '{"selected":[{"id":"first"}]}', "Unavailable"),
        ],
    )
    runs = "SELECT * FROM playlist_runs ORDER BY created"
    notices = "SELECT id,run FROM playlist_failure_notices"
    before = db.execute(runs).fetchall()
    assert apply_migrations(db, migrations[:57]) == 57
    [(first, run)] = db.execute(notices).fetchall()
    assert run == "failed"
    db.execute("DELETE FROM playlist_failure_notices WHERE id=?", [first])
    assert db.execute(runs).fetchall() == before
    assert apply_migrations(db, migrations[:57]) == 57
    assert not db.execute(notices).fetchall()
    retry = "UPDATE playlist_runs SET state=? WHERE id='failed'"
    db.execute(retry, ["queued"])
    db.execute(retry, ["failed"])
    [(second, run)] = db.execute(notices).fetchall()
    assert run == "failed" and second > first
    db.execute(retry, ["publishing"])
    assert not db.execute(notices).fetchall()
    db.execute(retry, ["failed"])
    db.execute("DELETE FROM playlist_owners WHERE id='listener'")
    assert not db.execute(notices).fetchall()
    assert not db.execute("PRAGMA foreign_key_check").fetchall()
    db.close()

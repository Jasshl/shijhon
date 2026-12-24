-- Dismissing a notice never changes the run, its error or its retry data.
-- A retry reuses the run ID. Never reuse a notice ID, even after clearing all.
CREATE TABLE playlist_failure_notices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run TEXT NOT NULL UNIQUE REFERENCES playlist_runs(id) ON DELETE CASCADE
);

INSERT INTO playlist_failure_notices(run)
SELECT id FROM playlist_runs WHERE state='failed' ORDER BY created, rowid;

CREATE TRIGGER playlist_failure_inserted AFTER INSERT ON playlist_runs
WHEN NEW.state='failed'
BEGIN
    INSERT INTO playlist_failure_notices(run) VALUES (NEW.id);
END;

CREATE TRIGGER playlist_failure_started AFTER UPDATE OF state ON playlist_runs
WHEN NEW.state='failed' AND OLD.state<>'failed'
BEGIN
    INSERT INTO playlist_failure_notices(run) VALUES (NEW.id);
END;

CREATE TRIGGER playlist_failure_ended AFTER UPDATE OF state ON playlist_runs
WHEN OLD.state='failed' AND NEW.state<>'failed'
BEGIN
    DELETE FROM playlist_failure_notices WHERE run=NEW.id;
END;

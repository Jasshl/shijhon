-- The album grouping (Navidrome 0.65's album rule, ``PID.Album`` or the library's own) that
-- Shijhon recorded for the library it adds music to (``navidrome/album_rule.py``): when the
-- rule in effect differs, Navidrome regroups the library and gives albums new IDs, so
-- nothing is added until the rule is set back or an administrator accepts the new one
-- (``accepted_by``: who; '' for the rule recorded when Shijhon first saw the library).
CREATE TABLE album_grouping (
    library_id INTEGER PRIMARY KEY,
    spec TEXT NOT NULL,
    recorded_at REAL NOT NULL,
    accepted_by TEXT NOT NULL DEFAULT ''
);

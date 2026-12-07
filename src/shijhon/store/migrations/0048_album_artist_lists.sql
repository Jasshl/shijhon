-- Albums credited to several artists in one text ("A & B") listed under each of them (the
-- owner, 2026-12-04): the artist lists' album pass gives every song of such an album the
-- list of album artists (``albumartists``) from the album's own release, also when its
-- songs' own credits differ (a guest on one track) or were listed one by one before.
--
-- A file's row in ``artist_lists`` stays the one record of what Shijhon added to it, and
-- ``state`` stays its own list's outcome: ``album_state`` 'written' says the album pass
-- gave it ``album_artists`` (named in ``previous`` with the rest, undone with them), also
-- when the song has no list of its own. A placeholder's row (kind 'placeholder') records
-- the album list the pass gave its tags, for the undo.
ALTER TABLE artist_lists ADD COLUMN album_state TEXT NOT NULL DEFAULT ''
    CHECK (album_state IN ('', 'written'));
-- The copies of an imported file that a later write's copy replaced: JSON list of {"name",
-- "size"}, each deleted (then its reservation released) after that write's transaction,
-- or by the next recovery.
ALTER TABLE artist_lists ADD COLUMN discard TEXT;
CREATE INDEX artist_lists_discard ON artist_lists (key) WHERE discard IS NOT NULL;
-- (The album pass looks up each song's row by its song ID.)
CREATE INDEX artist_lists_song ON artist_lists (song_id) WHERE song_id IS NOT NULL;

-- One row an album the pass looked at: 'written' (every song has ``names``, from
-- ``source``: 'release', 'tracks', or '<kind>_album' when a catalog for artist lists split
-- what the configured catalog names one artist), 'held' (``reason``: no list, one artist,
-- lists that differ, songs that cannot take it yet, ...) or 'failed' (a write or a catalog
-- that failed: ``reason``), each looked at again from ``retry_at`` - or at once when the
-- releases it was decided by (``evidence``, JSON list of refs) change. ``tagged``: the
-- releases whose album tags the pass gives the list, each recorded before its write (JSON
-- object, ref -> the list), for the undo.
CREATE TABLE album_artist_lists (
    album_id TEXT PRIMARY KEY,
    artist TEXT NOT NULL,                -- the album's joined artist text
    state TEXT NOT NULL CHECK (state IN ('written', 'held', 'failed')),
    reason TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    names TEXT,                          -- JSON list
    evidence TEXT,
    tagged TEXT,
    updated_at REAL NOT NULL,
    retry_at REAL
);

-- Delivered audio retagged in place (its credits, its album's list): the receipt of a swap
-- not committed yet, JSON {"old_size", "new_size"}. The row update that commits the retag
-- clears it; a recovery that finds it with the retag's backup puts the old audio back.
ALTER TABLE placeholders ADD COLUMN retag TEXT;

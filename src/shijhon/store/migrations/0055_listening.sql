-- An exclusion changes what informs taste. The play log and the library remain intact.
-- Refreshing a playlist replaces its snapshot with a new token. An old Undo cannot
-- undo that newer choice. One song can be covered by several independent choices.
CREATE TABLE taste_exclusions (
    owner_id TEXT NOT NULL,
    token TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('playlist','song')),
    item_id TEXT NOT NULL,
    name TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY(owner_id,token),
    UNIQUE(owner_id,kind,item_id)
) WITHOUT ROWID;
CREATE TABLE taste_excluded_songs (
    owner_id TEXT NOT NULL,
    token TEXT NOT NULL,
    song_id TEXT NOT NULL,
    recording TEXT NOT NULL,
    track_key TEXT NOT NULL DEFAULT '',
    album_id TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(owner_id,token,song_id),
    FOREIGN KEY(owner_id,token) REFERENCES taste_exclusions(owner_id,token) ON DELETE CASCADE
) WITHOUT ROWID;

ALTER TABLE taste_steering ADD COLUMN previous TEXT CHECK(previous IS NULL OR json_valid(previous));
CREATE TABLE taste_snoozes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    name TEXT NOT NULL,
    expires_at REAL NOT NULL,
    track TEXT CHECK(track IS NULL OR json_valid(track)),
    UNIQUE(owner_id,item_id)
);
CREATE INDEX taste_snoozes_expiry ON taste_snoozes(expires_at);

CREATE TABLE playlist_kept (
    run TEXT PRIMARY KEY REFERENCES playlist_runs(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    provisional TEXT NOT NULL UNIQUE,
    playlist_id TEXT NOT NULL DEFAULT '',
    verified INTEGER NOT NULL DEFAULT 0 CHECK(verified IN (0,1))
);

-- Home only needs the most recent played tracks for this listener and library.
CREATE INDEX collection_recent_plays ON collection_history(owner_id,library_id,played_at DESC)
    WHERE played_at>0;

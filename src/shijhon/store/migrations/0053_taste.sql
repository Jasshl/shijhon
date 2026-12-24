-- Each person's taste (``taste/``): what they played and heard, what Shijhon suggested to
-- them, how they steer suggestions, and the artist profile computed from it. Kept locally,
-- per account (Navidrome's user ID), bounded by its retention (``taste/tuning.py``), and
-- removed with the account (the hourly removed-account sweep). New tables only.

-- The play log: each play an app submitted (a ``scrobble`` submission, at the time it
-- gives) or a ``reportPlayback`` stop Navidrome counted. ``song_id``: Navidrome's song ID
-- as forwarded (a placeholder's own ID for a catalog song). Kept a year.
CREATE TABLE taste_plays (
    owner_id TEXT NOT NULL,
    played_at REAL NOT NULL,
    song_id TEXT NOT NULL,
    app TEXT NOT NULL DEFAULT '',
    via TEXT NOT NULL CHECK(via IN ('scrobble','report'))
);
CREATE INDEX taste_plays_owner ON taste_plays(owner_id, played_at);
CREATE INDEX taste_plays_time ON taste_plays(played_at);

-- The now-playing log: each report that a song plays (``scrobble`` with
-- ``submission=false``, ``reportPlayback`` starting or playing), owned songs too, with the
-- position in seconds when the app gave one. ``device``: the app's own instance ID when
-- the request gives one (Navidrome's ``X-ND-Client-Unique-Id``). Kept 90 days.
CREATE TABLE taste_now_playing (
    owner_id TEXT NOT NULL,
    reported_at REAL NOT NULL,
    song_id TEXT NOT NULL,
    app TEXT NOT NULL DEFAULT '',
    position REAL,
    device TEXT NOT NULL DEFAULT ''
);
CREATE INDEX taste_now_playing_owner ON taste_now_playing(owner_id, app, device, reported_at);
CREATE INDEX taste_now_playing_time ON taste_now_playing(reported_at);

-- Skips derived from the two logs: a song reported as playing, followed on the same app by
-- another song before it was half over and never played. 'definite': within 30 seconds;
-- 'probable': later. ``undone``: taken back on Your taste. ``history``: whether the song
-- had a completed play before the skip ('played', 'unplayed'; 'unknown' until Shijhon
-- knows, and only an 'unplayed' one counts against its artist). Kept a year.
CREATE TABLE taste_skips (
    owner_id TEXT NOT NULL,
    app TEXT NOT NULL,
    started_at REAL NOT NULL,
    song_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('definite','probable')),
    listened REAL NOT NULL,
    undone INTEGER NOT NULL DEFAULT 0 CHECK(undone IN (0,1)),
    history TEXT NOT NULL DEFAULT 'unknown' CHECK(history IN ('unknown','played','unplayed')),
    PRIMARY KEY(owner_id, app, started_at)
) WITHOUT ROWID;
CREATE INDEX taste_skips_time ON taste_skips(started_at);

-- The exposure log: each song Shijhon published to the person, in a mix ('mix': a
-- discovery mix; 'described': a described playlist; 'agent': an agent's playlist) or a
-- radio, with the run or seed it came from, its place and its numbers. Kept a year.
-- A radio's song is kept once per seed and day (``day``, UTC; '' for the others) by its
-- native ID when the library has it (``catalog_id``: the catalog ID the answer showed),
-- and counts as exposed only once a now-playing report for it followed (``started_at``).
CREATE TABLE taste_exposures (
    owner_id TEXT NOT NULL,
    exposed_at REAL NOT NULL,
    song_id TEXT NOT NULL,
    source TEXT NOT NULL CHECK(source IN ('mix','described','agent','radio')),
    run TEXT NOT NULL DEFAULT '',
    position INTEGER NOT NULL DEFAULT 0,
    numbers TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(numbers)),
    reason TEXT NOT NULL DEFAULT '',
    day TEXT NOT NULL DEFAULT '',
    catalog_id TEXT NOT NULL DEFAULT '',
    started_at REAL
);
CREATE INDEX taste_exposures_owner ON taste_exposures(owner_id, exposed_at);
CREATE INDEX taste_exposures_time ON taste_exposures(exposed_at);
CREATE UNIQUE INDEX taste_exposures_radio ON taste_exposures(owner_id, song_id, run, day)
    WHERE source = 'radio';

-- The account's ratings as Navidrome last gave them (its weekly read, its favorites, the
-- ratings apps set through Shijhon). ``first_seen``: when Shijhon first saw the rating (an
-- app's new rating starts it again); a rating seen by the first complete read is an
-- earlier one. ``changed_at``: when an app set it through Shijhon (0: read from
-- Navidrome); a read that began before it leaves it alone. Rating 0: an app cleared it.
CREATE TABLE taste_ratings (
    owner_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('song','album','artist')),
    item_id TEXT NOT NULL,
    rating INTEGER NOT NULL CHECK(rating BETWEEN 0 AND 5),
    first_seen REAL NOT NULL,
    changed_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY(owner_id, kind, item_id)
) WITHOUT ROWID;

-- How the person steers suggestions, each entry with where it came from and Undo
-- (``undone_at``). Hide a song, album or artist; Boost or Turn off an artist or a genre
-- (``item_id``: a genre's folded name); Love or Not for me on a song (Tune your taste;
-- ``artist_id``: its artist).
CREATE TABLE taste_steering (
    id INTEGER PRIMARY KEY,
    owner_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK(action IN ('hide','boost','turn_off','love','not_for_me')),
    kind TEXT NOT NULL CHECK(kind IN ('song','album','artist','genre')),
    item_id TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    artist_id TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL CHECK(source IN ('app','dashboard','agent')),
    created_at REAL NOT NULL,
    undone_at REAL,
    undone_by TEXT CHECK(undone_by IN ('app','dashboard','agent')),
    CHECK((action = 'hide' AND kind IN ('song','album','artist'))
        OR (action IN ('boost','turn_off') AND kind IN ('artist','genre'))
        OR (action IN ('love','not_for_me') AND kind = 'song'))
);
CREATE UNIQUE INDEX taste_steering_active ON taste_steering(owner_id, kind, item_id, action)
    WHERE undone_at IS NULL;

-- Per-person switches: ratings steer suggestions (on by default), and whether the ratings
-- given before Shijhon first read them count (the Undo of the earlier one-stars).
CREATE TABLE taste_settings (
    owner_id TEXT PRIMARY KEY,
    rating_steering INTEGER NOT NULL DEFAULT 1 CHECK(rating_steering IN (0,1)),
    earlier_ratings INTEGER NOT NULL DEFAULT 1 CHECK(earlier_ratings IN (0,1)),
    source TEXT NOT NULL CHECK(source IN ('app','dashboard','agent')),
    changed_at REAL NOT NULL
);

-- Each person's profile: when it was computed, when it is due again, and how its sources
-- answered ('sign_in' or 'unavailable': computed from Shijhon's own records alone).
-- ``ratings_at``: the last complete read of the account's ratings; ``ratings_first``: the
-- first one.
CREATE TABLE taste_profiles (
    owner_id TEXT PRIMARY KEY,
    computed_at REAL,
    due_at REAL NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT '',
    ratings_at REAL,
    ratings_first REAL
);

-- The artist profile: each artist's affinity and the evidence behind it (fading plays and
-- momentum, favorites, whole kept albums, ratings, skips) and a one-line reason.
CREATE TABLE taste_artists (
    owner_id TEXT NOT NULL,
    artist_id TEXT NOT NULL,
    name TEXT NOT NULL,
    affinity REAL NOT NULL,
    plays REAL NOT NULL DEFAULT 0,
    momentum REAL NOT NULL DEFAULT 0,
    play_count INTEGER NOT NULL DEFAULT 0,
    guest_count INTEGER NOT NULL DEFAULT 0,
    last_played REAL,
    favorites REAL NOT NULL DEFAULT 0,
    hand_favorites INTEGER NOT NULL DEFAULT 0,
    bulk_favorites INTEGER NOT NULL DEFAULT 0,
    featured_favorites INTEGER NOT NULL DEFAULT 0,
    kept_albums INTEGER NOT NULL DEFAULT 0,
    favorite_albums INTEGER NOT NULL DEFAULT 0,
    favorite INTEGER NOT NULL DEFAULT 0 CHECK(favorite IN (0,1)),
    rating REAL NOT NULL DEFAULT 0,
    skips REAL NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(owner_id, artist_id)
) WITHOUT ROWID;
CREATE INDEX taste_artists_affinity ON taste_artists(owner_id, affinity DESC);

-- New releases: the person's own choice per artist, over the automatic following.
CREATE TABLE new_release_follows (
    owner_id TEXT NOT NULL,
    artist_id TEXT NOT NULL,
    name TEXT NOT NULL,
    mode TEXT NOT NULL CHECK(mode IN ('always','never')),
    source TEXT NOT NULL CHECK(source IN ('app','dashboard','agent')),
    set_at REAL NOT NULL,
    PRIMARY KEY(owner_id, artist_id)
) WITHOUT ROWID;

-- Each saved release's ranking, computed by the daily check: through which followed
-- artist, its role on the release, affinity x role (``base``), the score that day (with
-- freshness and repeat damping) and a one-line reason.
CREATE TABLE new_release_scores (
    owner_id TEXT NOT NULL,
    ref TEXT NOT NULL,
    artist_id TEXT NOT NULL,
    role TEXT NOT NULL,
    base REAL NOT NULL,
    score REAL NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    computed_on TEXT NOT NULL,
    PRIMARY KEY(owner_id, ref)
) WITHOUT ROWID;

-- The accounts the hourly sweep removed: nothing of theirs is kept or computed again.
CREATE TABLE taste_removed (
    owner_id TEXT PRIMARY KEY,
    removed_at REAL NOT NULL
) WITHOUT ROWID;

-- The saved new releases have no ranking yet, and lists show the last ranking: each
-- account's check (which ranks them) is due at once.
UPDATE new_release_accounts SET next_at = 0;

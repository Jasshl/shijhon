-- Existing rating choices survive. People choose the listening switch, playlist
-- completion thresholds and release playlist independently of rating steering.
ALTER TABLE taste_settings ADD COLUMN stop_learning INTEGER NOT NULL DEFAULT 0
    CHECK(stop_learning IN (0,1));
ALTER TABLE taste_settings ADD COLUMN new_music TEXT NOT NULL DEFAULT 'rolling'
    CHECK(new_music IN ('rolling','weekly'));
ALTER TABLE taste_settings ADD COLUMN mix_percent INTEGER NOT NULL DEFAULT 80
    CHECK(mix_percent BETWEEN 1 AND 100);
ALTER TABLE taste_settings ADD COLUMN prompt_percent INTEGER NOT NULL DEFAULT 90
    CHECK(prompt_percent BETWEEN 1 AND 100);
ALTER TABLE taste_settings ADD COLUMN agent_percent INTEGER NOT NULL DEFAULT 90
    CHECK(agent_percent BETWEEN 1 AND 100);

ALTER TABLE taste_steering ADD COLUMN agent_id TEXT NOT NULL DEFAULT '';
ALTER TABLE taste_steering ADD COLUMN note TEXT NOT NULL DEFAULT '';
ALTER TABLE taste_steering ADD COLUMN consumed_at REAL;
ALTER TABLE taste_steering ADD COLUMN track TEXT CHECK(track IS NULL OR json_valid(track));

-- Keep the last decision by each grant for a target, in order, until the person
-- decides for themselves. Every row points back to the same personal choice.
-- Neither revoking a grant nor disconnecting it should prevent the person from
-- undoing its work.
CREATE TABLE taste_agent_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    agent_name TEXT NOT NULL,
    target TEXT NOT NULL CHECK(target IN ('hide','level','follow','ratings')),
    kind TEXT NOT NULL,
    item_id TEXT NOT NULL,
    action TEXT NOT NULL,
    name TEXT NOT NULL,
    note TEXT NOT NULL,
    created_at REAL NOT NULL,
    original TEXT NOT NULL CHECK(json_valid(original)),
    choice TEXT NOT NULL CHECK(json_valid(choice)),
    UNIQUE(owner_id, target, kind, item_id, agent_id)
);
CREATE INDEX taste_agent_undo ON taste_agent_changes(owner_id, agent_id, id);

-- Request replay and change accounting share one receipt per committed batch.
CREATE TABLE taste_agent_requests (
    owner_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    request_key TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    created_at REAL NOT NULL,
    changes INTEGER NOT NULL,
    reply TEXT NOT NULL CHECK(json_valid(reply)),
    PRIMARY KEY(owner_id, agent_id, request_key)
) WITHOUT ROWID;
CREATE INDEX taste_agent_day ON taste_agent_requests(owner_id, agent_id, created_at);
CREATE INDEX taste_agent_expiry ON taste_agent_requests(created_at);
CREATE INDEX taste_exposures_run ON taste_exposures(owner_id, run, position)
    WHERE source <> 'radio';

-- Public song and artist facts, shared across mixes.
CREATE TABLE discovery_cache (
    key TEXT PRIMARY KEY,
    expires REAL NOT NULL,
    data TEXT NOT NULL CHECK(json_valid(data))
) WITHOUT ROWID;
CREATE INDEX discovery_cache_expires ON discovery_cache(expires);

-- Older history and status consents did not cover taste and playlist feedback.
-- Keep tokens valid for their existing uses. Reopen any consent form that had
-- already reached permission selection with the old text.
ALTER TABLE agent_oauth_tokens ADD COLUMN discovery_consent INTEGER NOT NULL DEFAULT 0
    CHECK(discovery_consent IN (0,1));
UPDATE agent_oauth_flows SET expires=0 WHERE owner<>'';

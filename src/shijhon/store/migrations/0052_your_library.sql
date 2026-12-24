-- One built-in library per account, Your library (``collection/policy.py``): what the
-- account keeps - its imports and the songs linked to them, the songs and albums it
-- favorited, the albums it added explicitly, and its hand choices on the Collection page.
-- Plays, ratings, playlists (also imported ones), Shijhon's publications, preparations,
-- downloads, shares, bookmarks and queues add nothing. Original imported library,
-- Shijhon library and All are removed.

-- Each account's albums list: 'whole' lists the albums held as albums (own files, a
-- favorited album, an explicit add, a hand-added album); 'any' every album with a song
-- in the library.
ALTER TABLE collection_preferences ADD COLUMN album_list TEXT NOT NULL DEFAULT 'whole'
    CHECK(album_list IN ('whole','any'));
-- When the account last played the song (a scrobble, or a report that it is playing), for
-- the Collection page's "Recently played". ``activity`` stays the record of Listen and
-- Rate actions; neither brings anything into a library any more.
ALTER TABLE collection_history ADD COLUMN played_at REAL NOT NULL DEFAULT 0;
-- A play kept to record later keeps when it was played (0: not a play).
ALTER TABLE collection_pending ADD COLUMN played REAL NOT NULL DEFAULT 0;

-- Why music joined an account's library, with when (Shijhon's own time). 'add': an
-- explicit add, by the release's durable identity (``item``: the catalog release's ref,
-- ``<catalog>:<id>``; ``album_id``: the Navidrome album verified when it was added, and
-- ``via`` 'carryover' for the albums ``shijhon carry-over`` gave); it keeps that album.
-- The others record the time of a reason another table holds: 'favorite_song',
-- 'favorite_album', 'favorite_artist' (``item``: Navidrome's ID; ``collection_favorites``,
-- kept by triggers), 'import' (a track key; ``collection_originals``, by triggers) and
-- 'hand' (a track key added to Your library by hand; ``collection_membership``, by
-- triggers).
CREATE TABLE collection_reasons (
    owner_id TEXT NOT NULL,
    library_id TEXT NOT NULL,
    reason TEXT NOT NULL CHECK(reason IN
        ('add','favorite_song','favorite_album','favorite_artist','import','hand')),
    item TEXT NOT NULL,
    at REAL NOT NULL,
    album_id TEXT NOT NULL DEFAULT '',
    via TEXT NOT NULL DEFAULT '' CHECK(via IN ('','carryover')),
    PRIMARY KEY(owner_id,library_id,reason,item)
) WITHOUT ROWID;
CREATE INDEX collection_reasons_item ON collection_reasons(reason,item);
-- A hand addition to Your library is a reason; taken back (or made a removal), it goes.
-- (NOT EXISTS, not OR IGNORE: an upsert's own conflict handling overrides a trigger's.)
CREATE TRIGGER collection_membership_hand_inserted AFTER INSERT ON collection_membership
WHEN NEW.profile_id GLOB 'library-*' BEGIN
    INSERT INTO collection_reasons(owner_id,library_id,reason,item,at)
        SELECT NEW.owner_id,NEW.library_id,'hand',NEW.track_key,
        (julianday('now')-2440587.5)*86400.0 WHERE NEW.saved=1 AND NOT EXISTS
        (SELECT 1 FROM collection_reasons WHERE owner_id=NEW.owner_id
         AND library_id=NEW.library_id AND reason='hand' AND item=NEW.track_key);
    DELETE FROM collection_reasons WHERE NEW.saved IS NOT 1 AND owner_id=NEW.owner_id
        AND library_id=NEW.library_id AND reason='hand' AND item=NEW.track_key;
END;
CREATE TRIGGER collection_membership_hand_updated
AFTER UPDATE OF saved ON collection_membership WHEN NEW.profile_id GLOB 'library-*' BEGIN
    INSERT INTO collection_reasons(owner_id,library_id,reason,item,at)
        SELECT NEW.owner_id,NEW.library_id,'hand',NEW.track_key,
        (julianday('now')-2440587.5)*86400.0 WHERE NEW.saved=1 AND NOT EXISTS
        (SELECT 1 FROM collection_reasons WHERE owner_id=NEW.owner_id
         AND library_id=NEW.library_id AND reason='hand' AND item=NEW.track_key);
    DELETE FROM collection_reasons WHERE NEW.saved IS NOT 1 AND owner_id=NEW.owner_id
        AND library_id=NEW.library_id AND reason='hand' AND item=NEW.track_key;
END;
CREATE TRIGGER collection_membership_hand_deleted AFTER DELETE ON collection_membership
WHEN OLD.profile_id GLOB 'library-*' BEGIN
    DELETE FROM collection_reasons WHERE owner_id=OLD.owner_id AND library_id=OLD.library_id
        AND reason='hand' AND item=OLD.track_key;
END;
-- The custom library this upgrade made of what each account's apps showed before
-- ("Earlier additions"): a snapshot, not a new reason to keep music from the cleanup
-- (``collection/retention.py``).
ALTER TABLE collection_profiles ADD COLUMN earlier INTEGER NOT NULL DEFAULT 0
    CHECK(earlier IN (0,1));

-- === What each account's apps showed before (the removed rules) ======================

-- Every account Shijhon has a record of; ``hash`` names its built-in libraries' profiles
-- (none: it had none, and Your library's is made at its first use).
CREATE TEMP TABLE upgrade_owners AS
SELECT w.owner_id AS owner_id,
    (SELECT substr(p.id,instr(p.id,'-')+1) FROM collection_profiles p
        WHERE p.owner_id=w.owner_id AND p.kind='builtin' AND (p.id GLOB 'default-*'
        OR p.id GLOB 'original-*' OR p.id GLOB 'shijhon-*') LIMIT 1) AS hash,
    CASE WHEN v.active_profile_id IN ('original','shijhon','all') THEN v.active_profile_id
    ELSE 'all' END AS shown,
    CASE v.active_profile_id WHEN 'original' THEN 'original-*' WHEN 'shijhon' THEN 'shijhon-*'
    ELSE 'default-*' END AS shown_profiles
FROM (SELECT owner_id FROM collection_profiles WHERE kind='builtin'
    UNION SELECT owner_id FROM collection_preferences
    UNION SELECT owner_id FROM collection_history
    UNION SELECT owner_id FROM collection_favorites
    UNION SELECT owner_id FROM collection_originals
    UNION SELECT owner_id FROM collection_imported
    UNION SELECT owner_id FROM collection_carryover_owner) w
LEFT JOIN collection_preferences v ON v.owner_id=w.owner_id;

CREATE TEMP TABLE upgrade_original (
    owner_id TEXT NOT NULL, library_id TEXT NOT NULL, album_id TEXT NOT NULL,
    PRIMARY KEY(owner_id,library_id,album_id)
) WITHOUT ROWID;
INSERT OR IGNORE INTO upgrade_original
SELECT o.owner_id,r.library_id,r.album_id FROM upgrade_owners o CROSS JOIN collection_tracks r
JOIN collection_library_policy rp ON rp.library_id=r.library_id
WHERE r.original=1 AND r.present=1 AND rp.mode='legacy_shared'
UNION SELECT ro.owner_id,r.library_id,r.album_id FROM collection_originals ro
JOIN collection_tracks r ON r.library_id=ro.library_id AND r.track_key=ro.track_key
WHERE r.present=1 AND (r.original=1 OR ro.provenance_id GLOB 'link:*')
UNION SELECT f.owner_id,r.library_id,r.album_id FROM collection_favorites f
JOIN collection_tracks r ON r.library_id=f.library_id AND r.song_id=f.item_id AND r.present=1
WHERE f.kind='song'
UNION SELECT f.owner_id,f.library_id,f.item_id FROM collection_favorites f WHERE f.kind='album'
UNION SELECT i.owner_id,r.library_id,r.album_id FROM collection_imported i
JOIN collection_tracks r ON r.library_id=i.library_id AND r.song_id=i.song_id AND r.present=1
UNION SELECT hm.owner_id,r.library_id,r.album_id FROM collection_membership hm
JOIN collection_tracks r ON r.library_id=hm.library_id AND r.track_key=hm.track_key
WHERE hm.saved=1 AND hm.profile_id GLOB 'original-*';

CREATE TEMP TABLE upgrade_shijhon (
    owner_id TEXT NOT NULL, library_id TEXT NOT NULL, album_id TEXT NOT NULL,
    PRIMARY KEY(owner_id,library_id,album_id)
) WITHOUT ROWID;
INSERT OR IGNORE INTO upgrade_shijhon
SELECT h.owner_id,r.library_id,r.album_id FROM collection_history h
JOIN collection_tracks r ON r.library_id=h.library_id AND r.track_key=h.track_key
    AND r.present=1 AND r.original=0
WHERE h.activity=1
UNION SELECT a.owner_id,r.library_id,r.album_id FROM collection_carryover_owner a
CROSS JOIN collection_carryover c CROSS JOIN collection_tracks r
    ON r.release_key=c.release_ref AND r.present=1
UNION SELECT hm.owner_id,r.library_id,r.album_id FROM collection_membership hm
JOIN collection_tracks r ON r.library_id=hm.library_id AND r.track_key=hm.track_key
WHERE hm.saved=1 AND hm.profile_id GLOB 'shijhon-*';

CREATE TEMP TABLE upgrade_all_chosen (
    owner_id TEXT NOT NULL, library_id TEXT NOT NULL, album_id TEXT NOT NULL,
    PRIMARY KEY(owner_id,library_id,album_id)
) WITHOUT ROWID;
INSERT OR IGNORE INTO upgrade_all_chosen
SELECT hm.owner_id,r.library_id,r.album_id FROM collection_membership hm
JOIN collection_tracks r ON r.library_id=hm.library_id AND r.track_key=hm.track_key
WHERE hm.saved=1 AND hm.profile_id GLOB 'default-*';

-- The hand choices in the three built-in libraries, per song.
CREATE TEMP TABLE upgrade_choices (
    owner_id TEXT NOT NULL, library_id TEXT NOT NULL, track_key TEXT NOT NULL,
    a INTEGER, o INTEGER, s INTEGER,
    PRIMARY KEY(owner_id,library_id,track_key)
) WITHOUT ROWID;
INSERT INTO upgrade_choices
SELECT m.owner_id,m.library_id,m.track_key,
    max(CASE WHEN m.profile_id GLOB 'default-*' THEN m.saved END),
    max(CASE WHEN m.profile_id GLOB 'original-*' THEN m.saved END),
    max(CASE WHEN m.profile_id GLOB 'shijhon-*' THEN m.saved END)
FROM collection_membership m
JOIN collection_profiles p ON p.owner_id=m.owner_id AND p.id=m.profile_id AND p.kind='builtin'
GROUP BY m.owner_id,m.library_id,m.track_key;

-- The songs any built-in library showed the account (Original imported library, Shijhon
-- library and All, each whole albums by its rule and then its own hand choices),
-- whichever its apps used.
CREATE TEMP TABLE upgrade_old (
    owner_id TEXT NOT NULL, library_id TEXT NOT NULL, track_key TEXT NOT NULL,
    PRIMARY KEY(owner_id,library_id,track_key)
) WITHOUT ROWID;
INSERT INTO upgrade_old
SELECT owner_id,library_id,track_key FROM (
SELECT o.owner_id,t.library_id,t.track_key,
    COALESCE(ch.o,
        ((t.original=1 AND (lp.mode='legacy_shared' OR co.owner_id IS NOT NULL))
            OR coalesce(co.provenance_id,'') GLOB 'link:*')
        OR EXISTS (SELECT 1 FROM upgrade_original x WHERE x.owner_id=o.owner_id
            AND x.library_id=t.library_id AND x.album_id=t.album_id)) AS shown_o,
    COALESCE(ch.s,
        EXISTS (SELECT 1 FROM upgrade_shijhon x WHERE x.owner_id=o.owner_id
            AND x.library_id=t.library_id AND x.album_id=t.album_id)) AS shown_s,
    ch.a AS chosen_a,
    EXISTS (SELECT 1 FROM upgrade_all_chosen x WHERE x.owner_id=o.owner_id
        AND x.library_id=t.library_id AND x.album_id=t.album_id) AS album_a
FROM upgrade_owners o CROSS JOIN collection_tracks t
JOIN collection_library_policy lp ON lp.library_id=t.library_id
LEFT JOIN collection_originals co ON co.owner_id=o.owner_id AND co.library_id=t.library_id
    AND co.track_key=t.track_key
LEFT JOIN upgrade_choices ch ON ch.owner_id=o.owner_id AND ch.library_id=t.library_id
    AND ch.track_key=t.track_key
WHERE t.present=1)
WHERE shown_o OR shown_s OR COALESCE(chosen_a,shown_o OR shown_s OR album_a);

-- === Your library ==================================================================

-- Hand choices, one per song: the one the account's active library recorded (All for an
-- account whose apps used a custom library); without one, the choice the other built-in
-- libraries agree on, and where they disagree, All's: its own choice, else All showed the
-- song (one of the others added it). Never what the apps happened to show: a song absent
-- for a while, or an index not read yet, does not turn a choice around. The revision and
-- change come from a row with that choice (the active library's first), so Undo still
-- finds them.
CREATE TEMP TABLE upgrade_mapped (
    owner_id TEXT NOT NULL, library_id TEXT NOT NULL, track_key TEXT NOT NULL,
    saved INTEGER NOT NULL, revision INTEGER NOT NULL DEFAULT 0,
    last_operation TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(owner_id,library_id,track_key)
) WITHOUT ROWID;
INSERT INTO upgrade_mapped(owner_id,library_id,track_key,saved)
SELECT ch.owner_id,ch.library_id,ch.track_key,
    COALESCE(CASE o.shown WHEN 'original' THEN ch.o WHEN 'shijhon' THEN ch.s ELSE ch.a END,
    CASE WHEN max(coalesce(ch.a,coalesce(ch.a,ch.o,ch.s)),coalesce(ch.o,coalesce(ch.a,ch.o,ch.s)),
        coalesce(ch.s,coalesce(ch.a,ch.o,ch.s)))
        = min(coalesce(ch.a,coalesce(ch.a,ch.o,ch.s)),coalesce(ch.o,coalesce(ch.a,ch.o,ch.s)),
        coalesce(ch.s,coalesce(ch.a,ch.o,ch.s)))
    THEN coalesce(ch.a,ch.o,ch.s) ELSE coalesce(ch.a,1) END)
FROM upgrade_choices ch JOIN upgrade_owners o ON o.owner_id=ch.owner_id
WHERE coalesce(ch.a,ch.o,ch.s) IS NOT NULL;
UPDATE upgrade_mapped AS u SET
    revision=(SELECT m.revision FROM collection_membership m JOIN upgrade_owners o
        ON o.owner_id=m.owner_id
        WHERE m.owner_id=u.owner_id AND m.library_id=u.library_id AND m.track_key=u.track_key
        AND m.saved=u.saved AND (m.profile_id GLOB 'default-*' OR m.profile_id GLOB 'original-*'
            OR m.profile_id GLOB 'shijhon-*')
        ORDER BY m.profile_id GLOB o.shown_profiles DESC,m.revision DESC LIMIT 1),
    last_operation=(SELECT m.last_operation FROM collection_membership m JOIN upgrade_owners o
        ON o.owner_id=m.owner_id
        WHERE m.owner_id=u.owner_id AND m.library_id=u.library_id AND m.track_key=u.track_key
        AND m.saved=u.saved AND (m.profile_id GLOB 'default-*' OR m.profile_id GLOB 'original-*'
            OR m.profile_id GLOB 'shijhon-*')
        ORDER BY m.profile_id GLOB o.shown_profiles DESC,m.revision DESC LIMIT 1);

-- Your library's profile is named by its ID. A custom library of that name (names compare
-- ignoring case) gets the first free one of "<name> (custom)", "<name> (custom) 2"...,
-- archived libraries counted; then the profile is made, or the upgrade stops.
WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n
    WHERE i<=(SELECT count(*) FROM collection_profiles))
UPDATE collection_profiles AS p SET revision=revision+1,name=(SELECT
    CASE WHEN n.i=1 THEN p.name || ' (custom)' ELSE p.name || ' (custom) ' || n.i END
    FROM n WHERE NOT EXISTS (SELECT 1 FROM collection_profiles q WHERE q.owner_id=p.owner_id
        AND q.name=CASE WHEN n.i=1 THEN p.name || ' (custom)'
        ELSE p.name || ' (custom) ' || n.i END)
    ORDER BY n.i LIMIT 1)
WHERE p.kind='custom' AND EXISTS (SELECT 1 FROM upgrade_owners o
    WHERE o.owner_id=p.owner_id AND p.name='library-' || o.hash);
INSERT INTO collection_profiles(id,owner_id,kind,name,base_original,created)
SELECT 'library-' || hash,owner_id,'builtin','library-' || hash,1,
    (julianday('now')-2440587.5)*86400.0
FROM upgrade_owners WHERE hash IS NOT NULL;
INSERT INTO collection_membership
    (owner_id,profile_id,library_id,track_key,saved,revision,last_operation)
SELECT u.owner_id,'library-' || o.hash,u.library_id,u.track_key,u.saved,u.revision,
    u.last_operation
FROM upgrade_mapped u JOIN upgrade_owners o ON o.owner_id=u.owner_id
WHERE o.hash IS NOT NULL;

-- The changes made in the removed libraries are Your library's: its Recent changes, and
-- their Undo, act there, with their IDs. A request key two of them shared is made
-- distinct first: "<key>@<library>", or "<key>@<library>-2"..., the first no change of the
-- account in that library has (from one reading of the table; two keys made so cannot
-- be the same, as the part after the last "@" names the old library and the count).
CREATE TEMP TABLE upgrade_taken (
    owner_id TEXT NOT NULL, library_id TEXT NOT NULL, request_key TEXT NOT NULL,
    PRIMARY KEY(owner_id,library_id,request_key)
) WITHOUT ROWID;
INSERT OR IGNORE INTO upgrade_taken
SELECT owner_id,library_id,request_key FROM collection_operations
WHERE profile_id GLOB 'default-*' OR profile_id GLOB 'original-*'
    OR profile_id GLOB 'shijhon-*' OR profile_id GLOB 'library-*';
CREATE TEMP TABLE upgrade_shared (
    owner_id TEXT NOT NULL, library_id TEXT NOT NULL, request_key TEXT NOT NULL,
    PRIMARY KEY(owner_id,library_id,request_key)
) WITHOUT ROWID;
INSERT INTO upgrade_shared
SELECT owner_id,library_id,request_key FROM collection_operations
WHERE profile_id GLOB 'default-*' OR profile_id GLOB 'original-*'
    OR profile_id GLOB 'shijhon-*' OR profile_id GLOB 'library-*'
GROUP BY owner_id,library_id,request_key HAVING count(*)>1;
CREATE TEMP TABLE upgrade_moving (
    id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, library_id TEXT NOT NULL,
    base TEXT NOT NULL
) WITHOUT ROWID;
INSERT INTO upgrade_moving
SELECT op.id,op.owner_id,op.library_id,
    op.request_key || '@' || substr(op.profile_id,1,instr(op.profile_id,'-')-1)
FROM collection_operations op
JOIN upgrade_shared shared ON shared.owner_id=op.owner_id AND shared.library_id=op.library_id
    AND shared.request_key=op.request_key
WHERE op.profile_id GLOB 'default-*' OR op.profile_id GLOB 'original-*'
    OR op.profile_id GLOB 'shijhon-*';
CREATE TEMP TABLE upgrade_keys (id TEXT PRIMARY KEY, request_key TEXT NOT NULL) WITHOUT ROWID;
-- Each change steps over the taken keys one exact lookup at a time: no text function
-- reads the stored key, so a key with any character in it (also NUL) stays whole.
WITH RECURSIVE probe(id,owner_id,library_id,base,n) AS (
    SELECT id,owner_id,library_id,base,1 FROM upgrade_moving
    UNION ALL
    SELECT p.id,p.owner_id,p.library_id,p.base,p.n+1 FROM probe p
    WHERE EXISTS (SELECT 1 FROM upgrade_taken t WHERE t.owner_id=p.owner_id
        AND t.library_id=p.library_id
        AND t.request_key=CASE WHEN p.n=1 THEN p.base ELSE p.base || '-' || p.n END)
)
INSERT INTO upgrade_keys
SELECT id,CASE WHEN max(n)=1 THEN base ELSE base || '-' || max(n) END
FROM probe GROUP BY id;
UPDATE collection_operations SET
    request_key=(SELECT k.request_key FROM upgrade_keys k WHERE k.id=collection_operations.id)
WHERE id IN (SELECT id FROM upgrade_keys);
DROP TABLE upgrade_taken;
DROP TABLE upgrade_shared;
DROP TABLE upgrade_moving;
DROP TABLE upgrade_keys;
-- A change not finished, or stopped after its approval, in a library the account's apps
-- did not use is set aside for good (its choices may have lost to the active library's):
-- Retry never applies the rest of it, and what it did stays in Recent changes.
UPDATE collection_operations AS op SET state='discarded',
    error='The upgrade stopped this change, made in ' || CASE
        WHEN profile_id GLOB 'original-*' THEN 'Original imported library'
        WHEN profile_id GLOB 'shijhon-*' THEN 'Shijhon library' ELSE 'All' END
        || ' before Your library replaced it. Make a new change in Your library if you'
        || ' still want it.'
WHERE state NOT IN ('done','discarded')
AND (profile_id GLOB 'default-*' OR profile_id GLOB 'original-*'
    OR profile_id GLOB 'shijhon-*')
AND NOT profile_id GLOB (SELECT o.shown_profiles FROM upgrade_owners o
    WHERE o.owner_id=op.owner_id);
UPDATE collection_operations SET selection='library',
    profile_id='library-' || substr(profile_id,CASE WHEN profile_id GLOB 'original-*'
        THEN 10 ELSE 9 END)
WHERE profile_id GLOB 'default-*' OR profile_id GLOB 'original-*'
    OR profile_id GLOB 'shijhon-*';

-- The reasons recorded so far: explicit adds still listed in ``library_additions`` (its
-- newest requests per account; older ones are in Earlier additions), by the release and
-- the album the release, its owned album or its match record name; favorites; imports;
-- hand additions (by the trigger above, as they were written).
CREATE TEMP TABLE upgrade_adds AS
SELECT a.owner AS owner_id,a.library AS library_id,max(a.updated) AS at,
    substr(json_extract(j.value,'$.album_id'),7,instr(substr(json_extract(j.value,'$.album_id'),7),'.')-1) || ':' ||
    substr(json_extract(j.value,'$.album_id'),7+instr(substr(json_extract(j.value,'$.album_id'),7),'.')) AS item
FROM library_additions a, json_each(a.items) j
WHERE json_extract(j.value,'$.state') IN ('added','already_in_library')
AND json_extract(j.value,'$.album_id') GLOB 'sh.al.?*.?*'
GROUP BY 1,2,4;
INSERT OR IGNORE INTO collection_reasons(owner_id,library_id,reason,item,at,album_id)
SELECT d.owner_id,d.library_id,'add',d.item,d.at,
    COALESCE((SELECT r.album_id FROM releases r WHERE r.ref=d.item),
        (SELECT m.album_id FROM album_matches m WHERE m.release_ref=d.item
            AND m.outcome='complete' ORDER BY m.album_id LIMIT 1),
        (SELECT t.album_id FROM collection_tracks t WHERE t.library_id=d.library_id
            AND t.release_key=d.item ORDER BY t.present DESC LIMIT 1),'')
FROM upgrade_adds d;
DROP TABLE upgrade_adds;
INSERT OR IGNORE INTO collection_reasons(owner_id,library_id,reason,item,at)
SELECT owner_id,library_id,'favorite_' || kind,item_id,(julianday('now')-2440587.5)*86400.0
FROM collection_favorites;
INSERT OR IGNORE INTO collection_reasons(owner_id,library_id,reason,item,at)
SELECT owner_id,library_id,'import',track_key,created FROM collection_originals;

-- What Your library holds now, by its rule: the albums held as albums (imports - every
-- original while originals are shared -, favorited albums, explicit adds, hand-added
-- albums) and the favorited songs, then the hand choices.
CREATE TEMP TABLE upgrade_kept (
    owner_id TEXT NOT NULL, library_id TEXT NOT NULL, album_id TEXT NOT NULL,
    PRIMARY KEY(owner_id,library_id,album_id)
) WITHOUT ROWID;
INSERT OR IGNORE INTO upgrade_kept
SELECT o.owner_id,r.library_id,r.album_id FROM upgrade_owners o CROSS JOIN collection_tracks r
JOIN collection_library_policy rp ON rp.library_id=r.library_id
WHERE r.original=1 AND r.present=1 AND rp.mode='legacy_shared'
UNION SELECT ro.owner_id,r.library_id,r.album_id FROM collection_originals ro
JOIN collection_tracks r ON r.library_id=ro.library_id AND r.track_key=ro.track_key
WHERE r.present=1 AND (r.original=1 OR ro.provenance_id GLOB 'link:*')
UNION SELECT f.owner_id,f.library_id,f.item_id FROM collection_favorites f WHERE f.kind='album'
UNION SELECT k.owner_id,k.library_id,k.album_id FROM collection_reasons k
WHERE k.reason='add' AND k.album_id<>''
UNION SELECT k.owner_id,r.library_id,r.album_id FROM collection_reasons k
JOIN collection_tracks r ON r.library_id=k.library_id AND r.release_key=k.item
WHERE k.reason='add'
UNION SELECT u.owner_id,r.library_id,r.album_id FROM upgrade_mapped u
JOIN collection_tracks r ON r.library_id=u.library_id AND r.track_key=u.track_key
WHERE u.saved=1;

-- A custom library may not be named as the built-in one: it gets the first free name of
-- "Your library (custom)", "Your library (custom) 2"... (names compare as the table
-- does, ignoring case, archived libraries too).
WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n
    WHERE i<=(SELECT count(*) FROM collection_profiles))
UPDATE collection_profiles AS p SET revision=revision+1,name=(SELECT
    CASE WHEN n.i=1 THEN 'Your library (custom)' ELSE 'Your library (custom) ' || n.i END
    FROM n WHERE NOT EXISTS (SELECT 1 FROM collection_profiles q WHERE q.owner_id=p.owner_id
        AND q.name=CASE WHEN n.i=1 THEN 'Your library (custom)'
        ELSE 'Your library (custom) ' || n.i END)
    ORDER BY n.i LIMIT 1)
WHERE p.kind='custom' AND p.name='Your library';

-- Earlier additions: what any built-in library showed the account that Your library does
-- not show as an album (also a song it keeps alone, whose album leaves the Albums list).
CREATE TEMP TABLE upgrade_earlier (
    owner_id TEXT NOT NULL, library_id TEXT NOT NULL, track_key TEXT NOT NULL,
    PRIMARY KEY(owner_id,library_id,track_key)
) WITHOUT ROWID;
INSERT INTO upgrade_earlier
SELECT u.owner_id,u.library_id,u.track_key FROM upgrade_old u
JOIN collection_tracks t ON t.library_id=u.library_id AND t.track_key=u.track_key
LEFT JOIN upgrade_mapped m ON m.owner_id=u.owner_id AND m.library_id=u.library_id
    AND m.track_key=u.track_key
WHERE NOT (EXISTS (SELECT 1 FROM upgrade_kept k WHERE k.owner_id=u.owner_id
        AND k.library_id=t.library_id AND k.album_id=t.album_id)
    AND COALESCE(m.saved,1)=1);

-- A custom library of them for each account that has any: those songs as hand additions,
-- and the other songs of their albums as removals (as a copy of a library holds it). Its
-- name is the first free one of "Earlier additions", "Earlier additions 2"...
CREATE TEMP TABLE upgrade_earlier_profiles AS
WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n
    WHERE i<=(SELECT count(*) FROM collection_profiles))
SELECT e.owner_id AS owner_id,lower(hex(randomblob(16))) AS id,(SELECT
    CASE WHEN n.i=1 THEN 'Earlier additions' ELSE 'Earlier additions ' || n.i END
    FROM n WHERE NOT EXISTS (SELECT 1 FROM collection_profiles q WHERE q.owner_id=e.owner_id
        AND q.name=CASE WHEN n.i=1 THEN 'Earlier additions'
        ELSE 'Earlier additions ' || n.i END)
    ORDER BY n.i LIMIT 1) AS name
FROM (SELECT DISTINCT owner_id FROM upgrade_earlier) e;
INSERT INTO collection_profiles(id,owner_id,kind,name,base_original,mode,created,earlier)
SELECT id,owner_id,'custom',name,0,'saved',(julianday('now')-2440587.5)*86400.0,1
FROM upgrade_earlier_profiles;
INSERT INTO collection_membership
    (owner_id,profile_id,library_id,track_key,saved,revision,last_operation)
SELECT e.owner_id,p.id,e.library_id,e.track_key,1,0,''
FROM upgrade_earlier e JOIN upgrade_earlier_profiles p ON p.owner_id=e.owner_id;
INSERT OR IGNORE INTO collection_membership
    (owner_id,profile_id,library_id,track_key,saved,revision,last_operation)
SELECT DISTINCT e.owner_id,p.id,t.library_id,t.track_key,0,0,''
FROM upgrade_earlier e JOIN upgrade_earlier_profiles p ON p.owner_id=e.owner_id
JOIN collection_tracks r ON r.library_id=e.library_id AND r.track_key=e.track_key
JOIN collection_tracks t ON t.library_id=r.library_id AND t.album_id=r.album_id
WHERE NOT EXISTS (SELECT 1 FROM upgrade_earlier x WHERE x.owner_id=e.owner_id
    AND x.library_id=t.library_id AND x.track_key=t.track_key);

-- Apps that used a removed library use Your library; a custom library stays in use. A
-- personal library setup under review gives Your library the shared originals it shows
-- (``collection/origins.py``), as it gave them to All.
UPDATE collection_original_setup_profiles SET profile_id='library-' || substr(profile_id,9)
WHERE profile_id GLOB 'default-*';
UPDATE collection_preferences SET active_profile_id='library',revision=revision+1
WHERE active_profile_id IN ('all','original','shijhon');

-- The removed libraries go.
DELETE FROM collection_membership WHERE profile_id GLOB 'default-*'
    OR profile_id GLOB 'original-*' OR profile_id GLOB 'shijhon-*';
DELETE FROM collection_profiles WHERE kind='builtin' AND id NOT GLOB 'library-*';

-- Imported playlists bring nothing: the record of their songs goes.
DROP TRIGGER collection_imported_inserted_revision;
DROP TRIGGER collection_imported_deleted_revision;
DROP TRIGGER collection_imported_updated_revision;
DROP TABLE collection_imported;

-- Only what decides a selection counts its changes (``collection_revisions``): activity
-- and the carried-over albums no longer do; explicit adds and the albums-list choice do.
DROP TRIGGER collection_history_inserted_revision;
DROP TRIGGER collection_history_deleted_revision;
DROP TRIGGER collection_history_updated_revision;
DROP TRIGGER collection_carryover_inserted_revision;
DROP TRIGGER collection_carryover_deleted_revision;
DROP TRIGGER collection_carryover_updated_revision;
DROP TRIGGER collection_carryover_owner_inserted_revision;
DROP TRIGGER collection_carryover_owner_deleted_revision;
DROP TRIGGER collection_carryover_owner_updated_revision;
DROP INDEX collection_history_activity;
DROP TRIGGER collection_preferences_updated_revision;
CREATE TRIGGER collection_preferences_updated_revision
AFTER UPDATE OF owner_id,active_profile_id,album_list ON collection_preferences BEGIN
    INSERT INTO collection_revisions(scope,revision) VALUES ('owner:' || NEW.owner_id,1)
        ON CONFLICT(scope) DO UPDATE SET revision=revision+1;
END;
CREATE TRIGGER collection_reasons_inserted_revision AFTER INSERT ON collection_reasons
WHEN NEW.reason='add' BEGIN
    INSERT INTO collection_revisions(scope,revision) VALUES ('owner:' || NEW.owner_id,1)
        ON CONFLICT(scope) DO UPDATE SET revision=revision+1;
END;
CREATE TRIGGER collection_reasons_deleted_revision AFTER DELETE ON collection_reasons
WHEN OLD.reason='add' BEGIN
    INSERT INTO collection_revisions(scope,revision) VALUES ('owner:' || OLD.owner_id,1)
        ON CONFLICT(scope) DO UPDATE SET revision=revision+1;
END;
-- (An add verified again under another album changes what it keeps: ``album_id``.)
CREATE TRIGGER collection_reasons_updated_revision
AFTER UPDATE OF owner_id,library_id,reason,item,album_id ON collection_reasons
WHEN OLD.owner_id IS NOT NEW.owner_id OR OLD.library_id IS NOT NEW.library_id
    OR OLD.reason IS NOT NEW.reason OR OLD.item IS NOT NEW.item
    OR OLD.album_id IS NOT NEW.album_id BEGIN
    INSERT INTO collection_revisions(scope,revision) VALUES ('owner:' || NEW.owner_id,1)
        ON CONFLICT(scope) DO UPDATE SET revision=revision+1;
END;

-- Favorites of artists are kept too (the artists list shows them).
DROP TRIGGER collection_favorites_inserted_revision;
DROP TRIGGER collection_favorites_deleted_revision;
DROP TRIGGER collection_favorites_updated_revision;
CREATE TABLE collection_favorites_new (
    owner_id TEXT NOT NULL,
    library_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('song','album','artist')),
    item_id TEXT NOT NULL,
    PRIMARY KEY(owner_id,library_id,kind,item_id)
);
INSERT INTO collection_favorites_new SELECT owner_id,library_id,kind,item_id
FROM collection_favorites;
DROP TABLE collection_favorites;
ALTER TABLE collection_favorites_new RENAME TO collection_favorites;
-- The cleanup asks whether anyone keeps a release's songs or album as a favorite.
CREATE INDEX collection_favorites_item ON collection_favorites(kind,item_id);
-- Navidrome's own entry of an artist the account favorited, as the last read of its
-- favorites in the library's music folder gave it (name, sort name, roles, when it was
-- favorited): the artists list shows the artist while it is there. It goes with the
-- favorite, and whether it is there decides the account's lists, as a favorite does.
CREATE TABLE collection_artist_stars (
    owner_id TEXT NOT NULL,
    library_id TEXT NOT NULL,
    artist_id TEXT NOT NULL,
    entry TEXT NOT NULL CHECK(json_valid(entry)),
    PRIMARY KEY(owner_id,library_id,artist_id)
) WITHOUT ROWID;
CREATE TRIGGER collection_artist_stars_inserted_revision AFTER INSERT ON collection_artist_stars
BEGIN
    INSERT INTO collection_revisions(scope,revision) VALUES ('owner:' || NEW.owner_id,1)
        ON CONFLICT(scope) DO UPDATE SET revision=revision+1;
END;
CREATE TRIGGER collection_artist_stars_deleted_revision AFTER DELETE ON collection_artist_stars
BEGIN
    INSERT INTO collection_revisions(scope,revision) VALUES ('owner:' || OLD.owner_id,1)
        ON CONFLICT(scope) DO UPDATE SET revision=revision+1;
END;
CREATE TRIGGER collection_favorites_inserted_revision AFTER INSERT ON collection_favorites BEGIN
    INSERT INTO collection_revisions(scope,revision) VALUES ('owner:' || NEW.owner_id,1)
        ON CONFLICT(scope) DO UPDATE SET revision=revision+1;
    INSERT OR IGNORE INTO collection_reasons(owner_id,library_id,reason,item,at)
        VALUES (NEW.owner_id,NEW.library_id,'favorite_' || NEW.kind,NEW.item_id,
        (julianday('now')-2440587.5)*86400.0);
END;
CREATE TRIGGER collection_favorites_deleted_revision AFTER DELETE ON collection_favorites BEGIN
    INSERT INTO collection_revisions(scope,revision) VALUES ('owner:' || OLD.owner_id,1)
        ON CONFLICT(scope) DO UPDATE SET revision=revision+1;
    DELETE FROM collection_reasons WHERE owner_id=OLD.owner_id AND library_id=OLD.library_id
        AND reason='favorite_' || OLD.kind AND item=OLD.item_id;
    DELETE FROM collection_artist_stars WHERE OLD.kind='artist' AND owner_id=OLD.owner_id
        AND library_id=OLD.library_id AND artist_id=OLD.item_id;
END;
CREATE TRIGGER collection_favorites_updated_revision
AFTER UPDATE OF owner_id,library_id,kind,item_id ON collection_favorites BEGIN
    INSERT INTO collection_revisions(scope,revision) VALUES ('owner:' || NEW.owner_id,1)
        ON CONFLICT(scope) DO UPDATE SET revision=revision+1;
END;
-- An import's reason follows the account's credit.
CREATE TRIGGER collection_originals_reason_inserted AFTER INSERT ON collection_originals BEGIN
    INSERT OR IGNORE INTO collection_reasons(owner_id,library_id,reason,item,at)
        VALUES (NEW.owner_id,NEW.library_id,'import',NEW.track_key,NEW.created);
END;
CREATE TRIGGER collection_originals_reason_deleted AFTER DELETE ON collection_originals BEGIN
    DELETE FROM collection_reasons WHERE owner_id=OLD.owner_id AND library_id=OLD.library_id
        AND reason='import' AND item=OLD.track_key;
END;
CREATE TRIGGER collection_originals_reason_updated
AFTER UPDATE OF owner_id,library_id,track_key ON collection_originals BEGIN
    DELETE FROM collection_reasons WHERE owner_id=OLD.owner_id AND library_id=OLD.library_id
        AND reason='import' AND item=OLD.track_key;
    INSERT OR IGNORE INTO collection_reasons(owner_id,library_id,reason,item,at)
        VALUES (NEW.owner_id,NEW.library_id,'import',NEW.track_key,NEW.created);
END;

-- Every account's selection is worked out again.
UPDATE collection_revisions SET revision=revision+1;

DROP TABLE upgrade_owners;
DROP TABLE upgrade_original;
DROP TABLE upgrade_shijhon;
DROP TABLE upgrade_all_chosen;
DROP TABLE upgrade_choices;
DROP TABLE upgrade_old;
DROP TABLE upgrade_mapped;
DROP TABLE upgrade_kept;
DROP TABLE upgrade_earlier;
DROP TABLE upgrade_earlier_profiles;

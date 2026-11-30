-- Partly owned albums are shown complete and their missing songs added only when someone
-- uses one (the owner's decision of 2026-11-26): no songs are written ahead of use, there
-- is no dry run and no fill policy, Shijhon always picks an edition when several fit, and
-- an administrator can leave an album with only its own songs ("Don't complete"). The
-- album matches are converted once; library files are not touched (songs written ahead
-- that nobody has used stay where they are, and the cleanup takes them out when it is on).

-- A dry run's plan to fill an album: shown complete with it, its songs added when used. An
-- album that has its songs already (also under another catalog) stays filled.
UPDATE album_matches SET outcome = 'deferred', reason = ''
    WHERE planned = 1 AND outcome = 'filled'
    AND album_id NOT IN (SELECT owned_album_id FROM releases WHERE owned_album_id IS NOT NULL);

-- The review reasons that no longer wait for a person:
-- several editions, or another numbering: matched again, and picked.
DELETE FROM album_matches WHERE outcome = 'review' AND reason IN (
    'several plausible editions',
    'the release numbers its tracks differently from the owned files'
);
-- found only on releases with other titles, or on one whose tracks cannot be added without
-- mixing up the numbering: not completed (checked again after a week, or when the files
-- change).
UPDATE album_matches SET outcome = 'none', release_ref = NULL WHERE outcome = 'review'
    AND reason IN (
        'the owned tracks are only on releases with other titles',
        'the catalog lists the release''s tracks without numbers, and the owned files are'
        || ' numbered differently from its order',
        'the release has two tracks to add at one disc and track number'
    );
-- only a larger edition fits an album whose tracks run without a gap: complete as it is
-- (a bigger edition's songs still join it on their first use).
UPDATE album_matches SET outcome = 'complete', release_ref = NULL WHERE outcome = 'review'
    AND reason = 'only a larger edition matches; the owned album may be complete';
-- a track list that could not be read in full: tried again by itself.
UPDATE album_matches SET outcome = 'failed', attempts = 1 WHERE outcome = 'review'
    AND reason = 'the catalog''s track list could not be read in full';
-- the added songs did not join the album: needs a look, in the new words.
UPDATE album_matches SET reason = 'the added songs did not join the album'
    WHERE outcome = 'review' AND reason = 'the placeholders did not join the album';

-- Kept as they are: not completed by an administrator's choice.
UPDATE album_matches SET reason = 'an administrator chose not to complete it'
    WHERE outcome = 'kept';

-- Only an album shown complete keeps a plan (and a failed fill the release plan it had).
UPDATE album_matches SET plan = NULL WHERE outcome NOT IN ('deferred', 'failed');
UPDATE album_matches SET plan = NULL WHERE outcome = 'failed' AND plan IS NOT NULL
    AND CASE WHEN json_valid(plan) THEN json_type(plan, '$.release') IS NULL ELSE 1 END;

-- No more dry runs, and nothing filled automatically to hold back after the cleanup.
ALTER TABLE album_matches DROP COLUMN planned;
ALTER TABLE album_matches DROP COLUMN cleaned_at;

-- Track lists a dry run found changes in: read again, and applied, by the next runs.
DELETE FROM release_refreshes WHERE outcome = 'pending';

-- The removed settings' values saved in the dashboard.
DELETE FROM saved_settings WHERE section = 'fill'
    AND key IN ('library_pass', 'auto_pick', 'auto_min_songs', 'auto_min_share');

-- The stored states of a canceled audio preparation and music import are spelled
-- ``canceling`` and ``canceled`` (American English) instead of ``cancelling`` and
-- ``cancelled``. One rename with no old values kept: existing rows are converted, and the
-- index that allows one active preparation of a playlist per owner is made again with
-- the new value.
DROP INDEX audio_active_playlist;
UPDATE audio_batches SET state='canceling' WHERE state='cancelling';
UPDATE audio_batches SET state='canceled' WHERE state='cancelled';
UPDATE music_import_jobs SET state='canceled' WHERE state='cancelled';
CREATE UNIQUE INDEX audio_active_playlist ON audio_batches(owner, playlist_id)
    WHERE state IN ('queued','running','canceling');

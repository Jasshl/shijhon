-- Read a page in playlist order without sorting every song in the batch.
CREATE INDEX audio_positions ON audio_items(batch, position);

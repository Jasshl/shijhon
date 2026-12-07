-- The album releases that had a list of album artists of their own when the artist lists'
-- album pass (or an administrator's confirmed split) listed the album: JSON object, ref ->
-- that list, recorded before the pass's first write. Turning the setting off takes out of
-- Shijhon's own songs and releases only the lists Shijhon wrote or a fill copied from them,
-- never one of these. Set, even to an empty object, it also says that a write of the
-- album's list began.
ALTER TABLE album_artist_lists ADD COLUMN found TEXT;

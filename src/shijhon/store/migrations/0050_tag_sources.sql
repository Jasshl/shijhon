-- Community tags by where they came from, 'lastfm' or 'musicbrainz': each account chooses
-- its source of tags on the Playlists page. The tags cached so far are Last.fm's.
CREATE TABLE music_tags_by_source (
    artist TEXT NOT NULL,
    title TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('lastfm', 'musicbrainz')),
    tags TEXT NOT NULL,
    fetched REAL NOT NULL,
    PRIMARY KEY (artist, title, source)
);
INSERT INTO music_tags_by_source (artist, title, source, tags, fetched)
    SELECT artist, title, 'lastfm', tags, fetched FROM music_tags;
DROP TABLE music_tags;
ALTER TABLE music_tags_by_source RENAME TO music_tags;

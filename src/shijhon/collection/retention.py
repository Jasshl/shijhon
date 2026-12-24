# ruff: noqa: S608 -- the statements are constants; values are bound.
"""What keeps a release's metadata from unused-release cleanup whatever its age: an
explicit add to someone's library, a hand choice in a library (Your library or a custom
one), and a song of it an active import is linked to (the importer's own import,
``music_imports/overlap.py``). Audio eviction is independent.

Favorites keep a release too, by Navidrome's own records: the cleanup reads every
account's current favorites there (``navidrome/usage.py``), also those Shijhon never
saw, and a favorite taken back keeps nothing. Shijhon's copy of them
(``collection_favorites``) keeps a stand-in song only (``KEPT_SONG``).

The "Earlier additions" library the upgrade to schema 52 made is a snapshot of what the
apps showed before, not a new reason to keep music: its songs keep nothing here unless
``EARLIER_ADDITIONS_KEEP`` says so. A release taken out comes back when it is used, as any
other."""

# Whether the music in "Earlier additions" (``collection_profiles.earlier``) is kept from
# the cleanup.
EARLIER_ADDITIONS_KEEP = False

_KEEPING_PROFILE = (
    "" if EARLIER_ADDITIONS_KEEP else
    " AND NOT EXISTS (SELECT 1 FROM collection_profiles p WHERE p.owner_id=m.owner_id"
    " AND p.id=m.profile_id AND p.earlier=1)"
)  # fmt: skip
SAVED_RELEASE_SQL = (
    "SELECT 1 FROM collection_membership m JOIN collection_tracks t"
    " ON t.library_id=m.library_id AND t.track_key=m.track_key"
    " WHERE t.release_key=? AND m.saved=1" + _KEEPING_PROFILE + " LIMIT 1"
)
# An explicit add names the release itself (``collection_reasons.item``).
ADDED_RELEASE_SQL = "SELECT 1 FROM collection_reasons WHERE reason='add' AND item=? LIMIT 1"
IMPORTED_RELEASE_SQL = (
    "SELECT 1 FROM music_import_links l JOIN placeholders p ON p.song_id=l.song_id"
    " WHERE p.release_ref=? AND l.active=1 LIMIT 1"
)
# Each query (one parameter: the release's ref) with the reason the cleanup gives.
KEPT_RELEASE = (
    (ADDED_RELEASE_SQL, "added to a library"),
    (SAVED_RELEASE_SQL, "saved in a collection"),
    (IMPORTED_RELEASE_SQL, "an imported song"),
)
# A scheduled cleanup must not undo the decision to keep a partial album or
# change its remaining songs during review. A manual removal still checks usage.
CLEANUP_KEPT_RELEASE = (
    *KEPT_RELEASE,
    (
        "SELECT 1 FROM releases r JOIN album_matches m ON m.album_id=r.owned_album_id"
        " WHERE r.ref=? AND m.release_ref=r.ref AND m.outcome='review' LIMIT 1",
        "album kept or awaiting review",
    ),
)
# The same for one song (one parameter: its ID): what keeps a stand-in for a track the
# owner now has in the album (``PlaceholderEngine.remove_stand_in``).
KEPT_SONG = (
    (
        "SELECT 1 FROM placeholders p JOIN collection_reasons k"
        " ON k.reason='add' AND k.item=p.release_ref WHERE p.song_id=? LIMIT 1",
        "added to a library",
    ),
    (
        "SELECT 1 FROM collection_tracks t JOIN collection_favorites f"
        " ON f.library_id=t.library_id AND f.kind='song' AND f.item_id=t.song_id"
        " WHERE t.song_id=? LIMIT 1",
        "favorited",
    ),
    (
        "SELECT 1 FROM collection_membership m JOIN collection_tracks t"
        " ON t.library_id=m.library_id AND t.track_key=m.track_key"
        " WHERE t.song_id=? AND m.saved=1" + _KEEPING_PROFILE + " LIMIT 1",
        "saved in a collection",
    ),
    (
        "SELECT 1 FROM music_import_links WHERE song_id=? AND active=1 LIMIT 1",
        "an imported song",
    ),
)

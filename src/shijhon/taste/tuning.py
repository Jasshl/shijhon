"""Every tunable number of the taste model and the new releases ranking, in one place
(documented in ``docs/reference/taste.md``)."""

from __future__ import annotations

DAY = 86400.0

# --- the logs ---------------------------------------------------------------------------
PLAYS_KEEP_DAYS = 365  # the play log
NOW_PLAYING_KEEP_DAYS = 90  # the now-playing log
SKIPS_KEEP_DAYS = 365  # derived skips
EXPOSURES_KEEP_DAYS = 365  # the exposure log
FLUSH_SECONDS = 5.0  # what apps reported is written at most this late...
FLUSH_ITEMS = 200  # ...or as soon as this much waits
QUEUE_LIMIT = 20_000  # at most this much waits in memory (more is dropped, and logged)
DRAIN_SECONDS = 5.0  # at a stop, what waits is written once more, for at most this long
MAINTAIN_SECONDS = 3600.0  # retention and skip derivation run this often
# Skips (DESIGN section 9): a song reported as playing and followed on the same app by
# another song, never played (no play within the slack around it).
SKIP_SETTLE_SECONDS = 600.0  # a report is judged once its play had time to come
SKIP_WINDOW_SECONDS = 3 * DAY  # reports looked at again by each derivation
# Without an app instance ID, a song that comes back within its length (this long when it
# is not known) right after another may be a second device of the app: no skip.
UNKNOWN_LENGTH_SECONDS = 600.0
DEFINITE_SKIP_SECONDS = 30.0  # within min(this, half the song): a definite skip
PLAY_SLACK_SECONDS = 300.0  # a play this close to a listening is that listening's
# Radio exposures: a radio's song is recorded once per seed and day (UTC), and counts as
# exposed only once a now-playing report for it follows within this long. A radio song is
# never taken as ignored.
RADIO_STARTED_SECONDS = DAY

# --- the profile ------------------------------------------------------------------------
PROFILE_SECONDS = DAY  # each person's profile is computed again this often...
SOON_SECONDS = 120.0  # ...and this soon after a favorite, a rating or steering changed
RATINGS_SECONDS = 7 * DAY  # all of the account's ratings are read again this often
RATINGS_PAGES = 400  # at most so many pages of 500 songs are read for them
SKIP_HISTORY_READS = 50  # skipped songs whose earlier plays Navidrome is asked for, a pass
HALF_LIFE_DAYS = 90.0  # a play counts half after this many days
MOMENTUM_HALF_LIFE_DAYS = 14.0  # "what the person plays now", for later phases
W_PLAY = 2.0  # x ln(1 + fading plays)
GUEST_PLAY = 0.5  # a play of a song the artist does not lead
W_FAVORITE_SONG = 1.0  # x ln(1 + favorited-song weight)
FEATURED_FAVORITE = 0.33  # a favorited song the artist does not lead
HAND_FAVORITE = 3.0  # a song favorited on its own counts this many bulk favorites
BULK_STARS_PER_DAY = 50  # more song favorites than this on one day (UTC) are bulk
W_KEPT_ALBUM = 1.0  # x ln(1 + whole albums kept in Your library, as album artist)
KEPT_ALBUM_MIN_SONGS = 3  # an album kept whole has at least so many songs
W_FAVORITE_ALBUM = 1.5  # x ln(1 + favorited albums)
W_FAVORITE_ARTIST = 2.0  # a favorited artist (flat)
W_RATING = 1.0  # x sign(R) ln(1 + |R|), while rating steering is on
RATING_VALUE = {5: 1.0, 4: 0.5, 3: 0.0, 2: -0.5, 1: -1.0}  # each rating, in R
LOVE = 1.0  # Tune your taste's Love, in R (like 5 stars, whatever the rating switch)
NOT_FOR_ME = -0.5  # Not for me, in R: the artist a little rarer
W_SKIP = 0.5  # x ln(1 + fading skips), taken off
DEFINITE_SKIP = 1.0  # a definite skip, in the skips
PROBABLE_SKIP = 0.0  # a probable skip (still logged; counts nothing against the artist yet)
SKIP_LIKED_RATING = 4  # a skip of a song played before, favorited or rated this or more
# counts nothing against the artist; and at most one skip per artist and day (UTC) counts.
# Steering, for the suggestions of later phases (``TasteProfiles.steered``).
BOOST = 1.5  # an artist or genre boosted: times this...
BOOST_FLOOR = 2.0  # ...an artist's affinity counting at least this (boosting one at 0 counts)
TURN_OFF = 0.25  # turned off (soft): times this, and no longer a seed

# --- new releases -----------------------------------------------------------------------
FOLLOW_MIN = 1.0  # an artist is followed while their affinity is at least this...
MIN_FOLLOWED = 25  # ...or while among the so many strongest, when fewer reach it
ALWAYS_AFFINITY = 3.0  # an artist set to Always follow ranks with at least this affinity
SHOWN_MAX = 20  # the apps' newest list starts with at most so many releases...
SHOWN_MIN_SCORE = 1.5  # ...each with a score of at least this...
SHOWN_PER_ARTIST = 2  # ...and at most so many reached through the same artist
MIN_SHOWN = 5  # fewer passing the score: the best so many anyway (the same per artist)
# A check looks at the strongest followed artists first; those not looked at for a week
# go ahead of them for at most this share of the day's catalog requests.
STALE_SHARE = 0.25
ROLE = {"lead": 1.0, "first": 0.85, "co": 0.7, "featured": 0.3, "unclear": 0.5}
REPEAT = 0.8  # each further release reached through the same artist counts this much more
FRESH_FLOOR = 0.6  # freshness falls linearly from 1.0 on the day to this at the window's end
VERSION = 0.6  # a release whose title marks a version of another counts this much
# The words that mark a version, in a title's brackets or dash suffix ("(Piano Version)",
# "- Sped Up", "[Remixes]"); not in a qualifier that says "original" ("(Original Mix)").
# Editions (deluxe, expanded, anniversary) are not versions.
VERSION_WORDS = frozenset(
    {"piano", "remix", "remixes", "remixed", "rework", "reworked", "vip", "live", "acoustic",
     "unplugged", "stripped", "orchestral", "instrumental", "instrumentals", "acapella",
     "cappella", "karaoke", "sped", "slowed", "reverb", "nightcore", "edit", "edits", "mix",
     "mixes", "dub", "demo", "remaster", "remastered", "rerecorded", "recorded"}
)  # fmt: skip

# --- learning from published songs -------------------------------------------------------
SOURCE_PRIOR = 20.0  # equal starting evidence per source, in exposures
SOURCE_PLAY_RATE = 0.15  # starting probability of a play
SOURCE_MIN_SHARE = 0.15
SOURCE_MAX_SHARE = 0.60
SOURCE_HALF_LIFE_DAYS = 180.0
SOURCE_WINDOW_DAYS = 14  # a play anywhere in this window counts once
SOURCE_MIN_STARTS = 3  # distinct songs started in one publication before any negative
SOURCE_MAYBE_SKIP = 0.5  # a definite skip counts one
SOURCE_IGNORED = 0.2
IGNORED_DAYS = 56  # lower the priority of recently ignored songs

# Steering requests are accounted per person and grant, by UTC day.
AGENT_CHANGES_PER_DAY = 200
AGENT_BATCH_SIZE = 50
AGENT_RECEIPT_DAYS = 30

# Each value gives the percentage of places for the four groups, in order.
GROUPS = ("forgotten", "library", "deeper", "new")
DIAL = {
    20: (25, 35, 20, 20),
    35: (10, 30, 25, 35),
    50: (0, 20, 30, 50),
    70: (0, 10, 20, 70),
    85: (0, 5, 10, 85),
}
SOUND_WINDOW = 10
SOUND_PENALTY = 0.15
IGNORED_PENALTY = 0.5
TAG_MATCH = 0.4

# Discover Weekly prefers other starting points and less widely heard leads
# once these shares are filled. All three are soft preferences.
WEEKLY_LARGE_AUDIENCE = 100_000  # distinct ListenBrainz listeners of the lead
WEEKLY_LARGE_INTERVAL = 30
WEEKLY_SEED_INTERVAL = 15

# Discovery sources and the freshness of public music data.
ALBUM_DAYS = 180
FORGOTTEN_DAYS = 90
DEPTH = {20: 30, 35: 45, 50: 60, 70: 80, 85: 100}
ARTIST_SEEDS = 60
DEEP_ARTISTS = 40
SONGS_PER_NEIGHBOR = 5
SONGS_PER_ARTIST = 25
SEED_FAVORITE = 0.35
SOUND_SONGS = 100
FORGOTTEN_SONGS = 100
POPULARITY_SONGS = 500
TAG_SONGS = 500
LIBRARY_SONGS = 5000
ARTIST_SECONDS = 600
OPTIONAL_SECONDS = 15
COLD_ALBUM = 0.3
EXPLICIT_AFFINITY = 3.0
EXPLICIT_PLAYS = 10.0
BLEND_DAYS = 90
SEEDS = 40
SEEDS_PER_ARTIST = 3
SIMILAR_PER_SEED = 50
SIMILAR_DAYS = 30
POPULAR_DAYS = 14
TAG_DAYS = 60

# New from your artists.
RELEASE_DAYS = 30
RELEASE_MIN_SCORE = 1.0
RELEASE_LIMIT = 30
RELEASES_PER_ARTIST = 2
MAX_ALBUM_READS = 60
MAX_CATALOG_WAIT = 6 * 3600

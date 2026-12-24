# Taste: logs, steering and the profile

Shijhon keeps a small record of each person's listening and a profile of the artists that
matter to them. It guides discovery mixes and ranks new releases. All
of it is per account (Navidrome's user ID), kept in Shijhon's database, bounded by its
retention, and removed by the hourly check that removes what is kept of accounts
Navidrome no longer has. Every number below is in `src/shijhon/taste/tuning.py`.

## The logs

| Log | What is recorded | Kept |
|---|---|---|
| Plays (`taste_plays`) | Each submission Navidrome acknowledged: every song and time of an accepted `scrobble` (an offline batch's same song at two times is two plays), at the time the app gave, and each `reportPlayback` stop that raised Navidrome's play count: the song, the time, the app | a year |
| Now playing (`taste_now_playing`) | Each `scrobble` with `submission=false` (its first song, as Navidrome takes it) and each `reportPlayback` starting or playing that Navidrome's own checks accept, owned songs too: the song, the time, the app, the app's instance ID when it sends one (`X-ND-Client-Unique-Id`), and the position when the app gave one | 90 days |
| Exposures (`taste_exposures`) | Each song Shijhon published to the person: in a discovery mix, a described playlist or an agent's playlist (in the publication's own transaction), or in a radio answer, with the run or seed, the place, the numbers it was chosen by and its reason. A radio's song is kept once per seed and day (UTC) | a year |
| Skips (`taste_skips`) | Derived every hour from the two first logs | a year |

An app's request only adds a record to a queue in memory. The background writes the queue
every 5 seconds, or as soon as 200 records wait, in one transaction, so recording never
slows a scrobble. At most 20,000 records wait; more are dropped and counted in the log. A
batch that cannot be written waits again, and a stop writes what waits once more, for at
most 5 seconds. What an account removed by the hourly check still had waiting is not
written.

Apps ask for radios often and show only part of them, so a radio's song counts as
exposed only once a now-playing report for it follows within a day (`started_at`). A
radio song is never taken as ignored. A catalog song is kept by the library's song for it
when there is one, with its catalog ID beside it (`catalog_id`), so the radio's entry and
the play that follows are one song, whichever ID the app sends.

A **skip** is a song reported as playing and followed on the same app by another song,
with no play of it from 5 minutes before the listening to 5 minutes after the next song
began. How long it was heard is the time to the next song's report or, when the app gave
positions, the last position plus the time from that report to the next song. Under
`min(30 s, half the song)` it is a definite skip, under half the song a probable one. An
app that sends its instance ID has each device judged on its own. Without one, a change
of song after which the earlier song comes back within its length may be two devices of
the same app, and gives no skip. A report is judged once it is 10 minutes old, and each
skip is kept once. A skip can be taken back (`undone`), and then it no longer counts.

## Steering

**Exclude from my taste** leaves the selected songs out of listening evidence, including
earlier plays and skips, without deleting reports. Apps can report a play without the
playlist it came from. A playlist exclusion therefore covers its saved songs everywhere
until refreshed or removed. Each exclusion applies independently. Favorites, ratings
and explicit choices still count.

A 30-day hide expires automatically. Permanent hides last until undone. More and Less
on a song change the lead artist’s weight.

`taste_steering` holds each person's choices, each with its source (`app`, `dashboard`,
`agent`), when it was made and, once taken back, when and by whom:

- **Hide** a song, an album or an artist: never suggested.
- **Boost** and **Less** apply to artists and genres. Boost uses
  `max(affinity, 2.0) × 1.5` for artists. Less multiplies positive affinity by
  0.25 and stops using the artist as a starting point.
- **Love** and **Not for me** on a song, from Tune your taste: Love counts like five stars
  for its artist; Not for me hides the song and counts -0.5 for its artist. They replace
  each other, write no rating and add nothing to the library.

`taste_settings` holds the rating switch, on by default: one star on a song, an album or
an artist means never suggested, and four and five stars count for the artist. Ratings
are read from Navidrome as the account once a week (the artists `getArtists` lists, albums
by rating, and every song through `search3`), from its favorites at each profile, and as
apps set them through Shijhon. A weekly read replaces only what it covered: the listed
artists, the albums when it reached the unrated ones, and the songs when it read them to
the end. A rating or a clear an app made through Shijhon after the read began stays as the
app left it. A read that fails keeps the last ratings and is tried again within the hour;
only Navidrome's refusal of the saved sign-in counts as not signed in. A one-star rating
first seen by the first read is an earlier one; earlier ratings count from the first day,
and a second switch, `earlier_ratings`, is the Undo of those earlier one-stars. Other
ratings, and a one star an app gives again later, are not affected.

## The profile

Each person's profile (`taste_artists`) is computed in the background: once a day, about
two minutes after a favorite, a rating or a steering choice changed, and by the new
releases check when it is more than 12 hours old. An app's request never reads or
computes it. Each artist's affinity:

```
affinity = 2.0 x ln(1 + P)                plays
         + 1.0 x ln(1 + F)                favorited songs
         + 1.0 x ln(1 + K)                whole albums kept
         + 1.5 x ln(1 + favorited albums)
         + 2.0 if the artist is favorited
         + 1.0 x sign(R) x ln(1 + |R|)    ratings
         - 0.5 x ln(1 + S)                skips
```

- **P**, plays: each play of a song by the artist counts `0.5^(age / 90 days)`, half when
  the artist is not the song's lead artist. Plays come from the play log. What Navidrome
  counted beyond it (older plays, or apps that do not go through Shijhon) comes from the
  play counts of the account's 500 most recently played albums, dated at the album's last
  play when that was before the log began, else at the log's start, never later. The log
  starts empty, so this blend is what carries the profile at first; `log_days` says how
  far back the log reaches, and anything else that reads plays should blend the same way.
- **F**, favorited songs: 1 per song the artist leads, 0.33 per song they are featured
  on. A song favorited by hand counts 3 times one of a bulk favoriting, which is a day
  (UTC) with more than 50 song favorites.
- **K**: albums Your library keeps whole, with 3 or more songs and the artist as album
  artist.
- **R**, while rating steering is on: over the artist's songs, albums and the artist, 5
  stars +1, 4 stars +0.5, 2 stars -0.5, 1 star -1. Love +1 and Not for me -0.5 count
  either way.
- **S**: definite skips 1, fading with the same half-life, half for a guest on the song.
  Probable skips are logged but count 0 for now. A skip counts only for a song known to
  have had no earlier play, with no favorite and no 4 or 5 stars (skipping a song you like
  is mood), and at most one per artist and day (UTC). An earlier play is known from the
  log, else from Navidrome's play count for the song less the logged plays from the skip
  on (`getSong`, at most 50 a profile). Until then the skip is kept (`history`) but counts
  nothing, and without a saved sign-in it stays that way.

Each artist also keeps momentum (plays fading over 14 days), the counts behind each term
and a one-line reason. An account without a saved sign-in that Navidrome accepts gets a
profile from Shijhon's own records: the play log, the favorites the library index knows
(counted as bulk), its kept albums and the ratings read before. A profile is computed for
everyone with a play, a report, a steering choice, a saved sign-in or new releases turned
on, and not for an account the hourly check removed (`taste_removed`).

## New releases

A person follows the artists with an affinity of at least 1.0 (the 25 strongest when fewer
reach it) and those they set to Always follow (`new_release_follows`); Stop following
always wins. A hidden artist, or one
rated one star while rating steering is on, is not followed automatically. Each daily
check asks the catalog about the strongest followed artists first, an artist set to
Always follow counting with an affinity of at least 3.0. Artists not looked at for a week
go ahead of them for at most a quarter of the day's catalog requests, so that none waits
forever.

Each check ranks the saved releases in the window (`new_release_scores`). Boost
and Less affect the next ranking. They leave the follow list alone. Changing
a follow choice ranks the releases again.

```
score = affinity x role x version x freshness x repeat
```

- **role**: 1.0 when the artist is the whole credit, 0.85 when first in a joint credit,
  0.7 later in one, 0.3 when only featured ("feat." or "with" in the title, or after
  "feat." in the credit), 0.5 when the credit names them otherwise.
- **version**: 0.6 when the title marks a version of another release, a version word in
  its brackets or dash suffix (piano, remix, live, acoustic, instrumental, sped up,
  slowed, edit, remaster and the like, but not "Original Mix"); editions such as a deluxe
  are not versions.
- **freshness**: linear from 1.0 on the release day to 0.6 at the end of the 30-day
  window.
- **repeat**: the releases reached through the same artist count 1, 0.8, 0.64 and so on,
  in score order.
- A release reached through several followed artists takes the best score. An artist set
  to Always follow counts with an affinity of at least 3.0, so their own release stays
  above the cut for the whole window.

The reason is the artist's reason with the role, such as "you played Mira Quill 12 times,
last 5 days ago; 2 songs favorited by hand, leads it". Lists are read best first, in the
order the last ranking kept: a request computes nothing, and a release dated ahead lists
last from its day until the next check ranks it. The apps' newest list starts with at most 20 releases with a score of 1.5 or more, at most 2
of them reached through the same artist, counted after the releases the library shows
drop out. When fewer than 5 pass, the best 5 show all the same, still at most 2 per
artist.

## Discovery mixes

**Discover Weekly** excludes familiar lead artists. By default it aims for 85% of
its songs from new leads on albums you haven't started, with no familiar guests.
The rest can introduce new leads through familiar guests or albums.
In a 30-song mix, it aims for at most two picks inspired by the same artist
and one lead with at least 100,000 distinct ListenBrainz listeners. These
preferences ease when alternatives run out. With ListenBrainz enabled for
similar music, smaller audiences get a boost. Missing counts have no effect.

**On Repeat** ranks songs played in the last 30 days by play count. Navidrome
provides lifetime counts and the last play date, so with that history source the date
selects eligible songs and the lifetime count ranks them. **Rediscover** starts with
songs last heard at least 90 days ago. **Hidden Gems** takes unplayed songs from
started albums or artists with positive affinity.

The dial sets target shares. Existing mixes use the nearest setting. The choices
are interleaved, with room for a song you loved in Tune until it is published.

| Setting | Replays | Started albums | More by your artists | New artists |
|---|---:|---:|---:|---:|
| Familiar | 25% | 35% | 20% | 20% |
| Mostly familiar | 10% | 30% | 25% | 35% |
| Balanced | 0% | 20% | 30% | 50% |
| Mostly new | 0% | 10% | 20% | 70% |
| Adventurous | 0% | 5% | 10% | 85% |

A started album has a song you favorited or played in the last 180 days. Its
unplayed songs can qualify across Your library, Recently played and Earlier additions.
The last ten selections influence how much the next song's tags count against it.

For new artists, sources start equally with a prior of 20 suggestions at a 15% play
rate. A play within 14 days credits each source of the song once. After three distinct
songs from a publication have started, a definite skip counts against a source by 1,
a possible skip by 0.5 and a song never started by 0.2. The last of these waits for
the full 14 days and counts only while start records remain. Evidence loses half
its weight in 180 days. Where several sources are available, each gets between
15% and 60% of the new-artist places. With seven or more sources, half the
places are split evenly and the rest reflect listening. Radio does not teach these shares.

**New from your artists** takes releases scoring at least 1.0, newest first, at most
two per artist and 30 songs total. It checks up to 60 releases, using the song with
the highest cached popularity or the first track in a tie. The pick stays the same
for 30 days. The daily edition drops played songs and can empty an unchanged list.
The weekly edition covers seven days and keeps the previous list in an empty week.

Song radio allows four songs by the starting artist and two per other lead artist
in 50. Radio reads each person's hides and one-star exclusions from memory. It keeps
Navidrome's order for the songs it uses from Navidrome.

**Stop learning from listening** switches off new play, now-playing and exposure
records and excludes listening evidence from discovery. Existing records keep their
retention periods. Favorites, ratings and explicit choices can still guide suggestions.

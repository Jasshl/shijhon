# How it works

Your apps talk to Shijhon as they would to Navidrome, and Shijhon passes their requests on
unchanged. It adds results from the catalog to the answers for searches, artist pages and
albums. Navidrome checks every login.

## Placeholders

- **When you use a catalog track**, Shijhon writes its whole release into a **placeholder
  folder** in your library: silent FLAC files with the right tags. Any of these counts as
  a use: the app's "now playing" report, a favorite, a rating, a playlist entry, a
  bookmark, a share, a download, or a stream that has to be converted. Navidrome scans the
  files, so they become normal tracks with real IDs. Looking at catalog items, and playing
  them as plain streams, writes nothing. Most apps send the "now playing" report when a
  song starts, so playing a song usually adds its album. An app that sends it late, or
  not at all, adds nothing by playing, and there a favorite or a playlist entry is the
  reliable way to add the album.
- **Streams** come from your add-ons, and seeks are served from what Shijhon has received
  ([add-ons](add-ons.md#the-plan)). They are not stored in your library unless **Keep
  streamed songs** is on (the Cleanup page,
  [`keep_streamed_audio`](configuration.md#delivery)). With it on, a song whose whole
  audio Shijhon received replaces its placeholder, as a download does, and Navidrome
  serves it from then on. In the common formats the stream already is that file, with
  the song's tags in it, so nothing changes for an app that was in the middle of it. If the
  app disconnects before Shijhon has received the whole song, the song is not kept.
- **Conversions** are streams in another format, or at a lower bitrate than the add-on's
  audio has. When Navidrome would convert such a stream into MP3, Opus or AAC with its
  built-in settings, Shijhon converts it the same way as the add-on's audio arrives, so it
  starts as quickly as a plain stream. It is a play like any other: the song stays a
  placeholder unless **Keep streamed songs** is on and Shijhon received the whole song, and
  then the file kept is the song itself, not the converted stream. A conversion Shijhon
  cannot stream that way (a conversion to FLAC, a seek by `timeOffset`, an M4A file whose
  index comes after its audio, an Ogg Opus or Vorbis file or a fragmented MP4 with lossy
  audio, Navidrome transcoding settings you changed, or more than
  [`stream_conversions`](configuration.md#delivery) at once) is downloaded first, as below.
- **Downloads, the jukebox, share links** and conversions Shijhon does not stream need
  the whole song. Shijhon fetches the song first and puts it in place of the placeholder,
  and Navidrome serves and converts it from there. Saved songs, kept streams included, turn back into
  silent placeholders after 30 days unused. Once saved audio takes more than 10 GB, the
  least recently used turn back first ([`delivered_days`,
  `delivered_gb`](configuration.md#delivery)).
- **A song or album credited to several artists** ("A & B") gets each artist named in its
  tags when the catalog lists them. Navidrome then gives A and B their own pages and
  pictures instead of an artist called "A & B". A band whose name has an "&" or a comma
  stays one artist. When
  the catalog's answer does not list the artists, Shijhon looks for them later in the
  background ([detailed rules](reference/how-it-works.md#placeholders-of-joined-credits)).
- **A track found in your library** on another release (the single of an album track, say)
  plays your own file.
- **A song whose file is below your [minimum audio quality](configuration.md#audio-quality)**
  (set on the Audio quality page) plays from the add-ons when they have it.

## The daily cap on adding

An administrator can set how many catalog releases each account may add to the library
within 24 hours: **Releases a user may add each day** on the Catalog page, or
[`user_releases_per_day`](configuration.md#catalog-and-search). It is 0 by default, which
means no limit, and a change applies at once.

A release counts for the account whose action first writes it into the library, however
that happens: an app's play report, favorite or playlist entry, a download, a playlist
Shijhon publishes, an import or an agent's addition. Navidrome administrators are not
limited. The songs added to complete an album you own part of count for nobody, also when
your own use adds them ([completing albums](#completing-albums-you-own-part-of)). The
count covers the 24 hours before a request, not a calendar day.

At the cap nothing is written, and apps get an error that says the daily limit of added
releases is reached. Catalog songs still play as plain streams, and music in the library
plays as usual. A playlist Shijhon makes is published without the songs whose releases
are over the cap, and it says how many were left out. A playlist import or a music import
stops at the cap, keeps what fitted, and goes on from there when it is retried or
resumed. The Collection page tells each limited account how many releases it has added
and, at the cap, from when it can add more. The
[detailed rules](reference/how-it-works.md#the-daily-cap-on-adding) cover requests that add
several releases, scheduled refreshes, imports and agents.

## Artist pictures

Artists without a picture in Navidrome get the catalog artist's picture, and every app
shows it. These are artists whose folders have no picture and for whom Navidrome's
external services find none. Shijhon sets the picture through the same upload Navidrome's
own interface offers.

Shijhon uses a catalog artist's picture only when it can tell it is the same artist. That
is the artist credited on songs Shijhon added, or the only one of that name whose release
titles match the artist's albums or songs in your library. An artist without such a match
gets no picture, and the catalog is asked again a month later ([how the artist is
chosen](reference/how-it-works.md#artist-pictures)).

Shijhon goes through the artists in the background, one at a time with a short pause
between them. The first round begins a few minutes after Shijhon starts and, for a large
library, takes an hour or two. After that, Shijhon looks for artists without a picture
every 6 hours.

A picture you replace or remove in Navidrome stays your choice: Shijhon leaves that artist
alone from then on. When Navidrome's external services later find a picture of their own
for the artist, Shijhon removes its picture so that Navidrome can show theirs. Shijhon
does not notice a picture file added to the artist's folder later. To show that picture,
remove Shijhon's picture in Navidrome. Turning off **Pictures for artists without one**
(the Catalog page, under Advanced settings,
[`artist_pictures`](configuration.md#catalog-and-search)) removes the pictures Shijhon
set, except those you changed.

## Radio and similar artists

A radio is made the same way for every song, album and artist, whether it is in your
library or only in the catalog. Its songs are what ListenBrainz and Last.fm list as
similar, in their order, so a radio started from a song you own also brings music you do
not have yet.

ListenBrainz lists the songs and artists its listeners play together. It is on by default
for everyone ([`[listenbrainz]`](configuration.md#listenbrainz)). Last.fm lists similar
songs and artists. It is asked only for a person who has set up Last.fm on the Playlists
page ([playlists.md](playlists.md#discovery-playlists)), with that person's key. A song's
radio is the songs listed as similar to it, found in the catalog, or in your library when
the catalog lacks one. An artist's radio, and an album's, mixes the top songs of the
artist and of similar artists, and a compilation's those of its leading performers. An artist's similar
artists, on its page, are the ones listed: your library's artist of that name if you have
one, and the catalog's artist otherwise.

A radio song that is in your library appears as your library's own entry. The others
are catalog songs like those in search results, and they play and go into playlists and
favorites the same way. Getting a radio adds nothing to your library. For music in your
library, Navidrome's own radio fills up a radio that has fewer songs than the app asked
for, after the similar songs, and Navidrome's own similar artists follow the listed ones
on an artist's page. The rest of an artist's information, such as the biography and the
pictures, stays Navidrome's.

The first radio from an item answers as soon as its first songs are found, in their order:
as many as the app asked for, or the first ten when finding more takes longer than a
second. Placeholders, and songs of releases Shijhon matched to the catalog, are found in
your library without asking the catalog, so they come at once. It never waits longer than
a search (`[search] budget_seconds`), and then starts with the songs found by then.
Shijhon finds the rest in the background, without taking all of what an add-on allows at
once, saves each radio and refreshes it after a day (`[search] radio_max_age_days`), so a
radio asked for again answers at once and has the rest. When an app asks for a few songs
at a time, they are picked at random from the radio's most similar
songs, so it does not get the same ones each time (`[search] radio_varied_picks`). An artist's page never waits for its similar artists: they appear from the second time it is opened.

When ListenBrainz is off, a person without Last.fm gets Navidrome's own answer, as before.
Everyone gets that answer while `[search] radio` is off, and also whenever nothing similar
is known. The [detailed rules](reference/how-it-works.md#radio-and-similar-artists) say how
the two lists are combined, how ListenBrainz's songs are found and when a source is not
asked. What is sent to Last.fm and ListenBrainz is listed under [privacy and
security](privacy-and-security.md#network).

## Each artist of a joined credit

**Each artist of a joined credit** is on by default (the Catalog page, under Advanced
settings, [`artist_lists`](configuration.md#catalog-and-search)). With it, a song credited
to "Lumen Vale & Orrin Pike" or "Lumen Vale, Orrin Pike" gives each of them a page and a
picture of their own, instead of one artist named after the whole credit. When a catalog
lists the song's artists, Shijhon adds them to the file as the standard list of artists
(`ARTISTS`). The artist text the file shows stays as it is. Credits joined with " / ",
" feat. " or "; " already show as separate artists, since Navidrome splits those itself.

The list comes from a catalog: the catalog in use, any catalog adapters named in
**More catalogs for artist lists**
([`artist_lists_catalogs`](configuration.md#catalog-and-search); none by default), and the
add-ons that are a catalog only. Shijhon uses a list only when the catalog's names, with
nothing but separators between them, are exactly the file's text. A band such as "Salt,
Ash & Ember" therefore stays one artist, and Shijhon never splits a text on its own. It
writes only the lists and, where a file has no album artist, the album artist. Every other
tag stays as it was.

Your imports and Shijhon's own songs get their lists with the setting alone. Files in your
music folder get them only when **Also fix files in your music folder** is on too (the
Catalog page, under Advanced settings,
[`artist_lists_library`](configuration.md#catalog-and-search); off by default), and the
folder is writable for Shijhon
([deployment](deployment.md#what-shijhon-needs-from-navidrome),
[NixOS](nixos.md#your-music-folder)). A changed file gets a new modification time, so with
Navidrome's `RecentlyAddedByModTime` on, its songs move up among the recently added. Once
no song credits the joined artist ("A & B") any more, Navidrome drops that artist, with
any star or rating it had. Turning either setting off restores the files Shijhon changed,
as long as they are still as Shijhon left them.

Shijhon looks at such songs in the background, a few minutes after it starts and then
every 6 hours. To see what it would do before it writes anything, start Shijhon with
`SHIJHON_ARTIST_LISTS_REPORT=1`: it then logs how many songs would get a list, and writes
nothing. The [detailed rules](reference/how-it-works.md#each-artist-of-a-joined-credit)
cover the sources' order, which files are left alone and how a write is checked.

## New releases

For each account that turns on **New releases** ([your
collection](collection.md#new-releases)), Shijhon follows the artists the account
favorited in Navidrome, the artists of its favorite albums and songs, and its 25 most
played artists. Once a day it checks their releases in the background. A release from the
last 30 days ([`new_releases_days`](configuration.md#catalog-and-search)) counts as new
when your library's albums lack it.

In apps, the new releases come first in the list of newest albums, followed by
Navidrome's own list. They are catalog albums like those in a search, and nothing is
written to your library until you use one. A release leaves the list once it is in your
library or older than the 30 days. The followed artists and the releases found are kept
per account; other accounts never see them, and turning the feature off removes them.
The [detailed rules](reference/how-it-works.md#new-releases) say how the most played
artists are counted, how many artists a check asks about and which releases count as
new.

## Accounts for sound analyzers

A sound analyzer such as AudioMuse-AI signs in like any app, lists your library and
downloads every song to analyze it. Give it a Navidrome account of its own (with access to
your library) and name that account in
[`[placeholders] real_audio_accounts`](reference/settings.md#top-level-server-navidrome-placeholders):

```toml
[placeholders]
real_audio_accounts = ["audiomuse"]
```

That account sees only songs whose audio is in your library: your own and imported files,
and catalog songs whose audio was downloaded into the library. Placeholders and catalog
results are left out of everything it lists, and a request to play one gets "not found"
without starting a download. Sharing and the jukebox are off for it. These limits apply to
requests through the Subsonic API, which analyzers use. Navidrome's own website is not
limited this way, so use the account only for the analyzer. Every other account is
unchanged ([in detail](reference/how-it-works.md#accounts-for-sound-analyzers)).

## Completing albums you own part of

When you own part of an album, your apps show the whole album, with the complete song
count and length, as soon as Shijhon has matched it with a catalog release. Albums are
matched when an app first shows them, and by a slow background check of your whole
library. The missing songs play from your add-ons. They are added to your library only
when someone first plays, stars or saves one of them, or stars the album itself. Your own
files never change unless you turn on **Also fix files in your music folder**
([above](#each-artist-of-a-joined-credit)).

When several editions fit, Shijhon picks the most likely one. Until someone uses one of
the added songs, an administrator can change the edition on the Library page, or choose
**Don't complete** to leave the album with only its own songs. A changed edition is
written ahead of use no more than the first one: its songs are added when someone next
uses one. Once an added song has been used, the album keeps its edition, so favorites,
playlists and play counts stay.

An album that no release completes shows only your songs, and it can't be completed by
hand. Albums without a match are checked again after a week, or when their files change,
and searches and artist pages show the catalog's versions of them beside them. An album an
administrator chose not to complete hides every catalog album of the same name and artist
instead, whatever its edition, and their songs in search results, so apps never show two
albums of one name. The few albums
Shijhon cannot complete safely by itself, such as one whose release is already in your
library as another album, or a completed album whose own files changed after songs were
added to it, wait under **Needs a look** on the Library page.

The [detailed rules](reference/how-it-works.md#completing-albums-you-own-part-of) cover
how an edition is picked, what happens to song IDs after a change of edition, and when a
catalog release joins an album you have.

### Track lists read again

A release in your library keeps the track list the catalog had when it was added. The
background check reads these lists again from the catalog, about once a month, or once a
week while a release is new. It adds tracks the catalog has added since as placeholders in
the same album, and corrects the length of songs that have no audio yet. Nothing is
removed or renumbered, and your own files never change. The Library page shows what the
latest readings added and corrected, and
[`[fill] refresh_track_lists`](configuration.md#fill-and-cleanup) turns this off
([detailed rules](reference/how-it-works.md#track-lists-read-again)).

## The cleanup

The cleanup is off by default. When it is on, it removes catalog releases, and songs
added to complete your albums, that nobody has used, after a set number of days. It takes out whole releases only. A release
is kept once a daily check has seen any user use it: a favorite, a rating, a play, a
playlist entry, a queue, a bookmark or a share, even one undone since. The daily checks
note these uses whether the cleanup is on or not. They read them through the [usage
export](deployment.md#the-usage-export), so set that up early. A release taken out comes
back, normally with the same song IDs, when an app uses one of its old IDs in a way that
adds songs to the library. An album whose added songs were taken out is still shown
complete, and they are added again when one of them is used.

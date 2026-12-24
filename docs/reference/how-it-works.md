# How it works in detail

The exact rules behind the overview in [how it works](../how-it-works.md): what the
daily cap counts, how artists and releases are chosen, and what the background passes
change.

## The daily cap on adding

An administrator can set how many catalog releases each account may add to the library
within 24 hours: **Releases a user may add each day** on the Catalog page, or
[`user_releases_per_day`](../configuration.md#catalog-and-search). It is 0 by default, which
means no limit, and a change applies at once.

- A release counts for the account whose action writes its first files into the
  library, whatever the way: an app's play report, favorite, rating, playlist entry,
  queue, bookmark, share, download or converted stream; a playlist Shijhon publishes for
  the account, from the dashboard or an agent; a playlist import; the catalog's version
  of an imported album; a change on the Collection page that brings music back.
- Navidrome administrators are not limited. The songs added to complete an album you own
  part of count for nobody, also when the account's own use adds them: a play report, a
  favorite or a playlist entry of one of its songs, a star of the album itself, a song of
  it that an agent or a playlist adds, or an old ID that brings back songs the cleanup took
  out of it. A request takes no place for such a release, and nothing already in the
  library counts either, whoever added it. This holds also before the background check has
  matched that album: where the account's cap refuses the places a request needs, also
  because another request took them a moment before, Shijhon asks of each release whether
  its use would complete an album of yours, and such a release takes no place. A playlist
  asks this before it leaves any song out. A release that is added as an album of its own
  after all is counted when it is written. Whether an account is an administrator is read from Navidrome when
  its release is about to be written, and an answer is used for 5 seconds at most, so an
  account that stops being one is counted from then on, also in the middle of a request.
- The count is of the 24 hours before the request, not of a calendar day, so a new day
  brings nothing back at once. Each release stops counting 24 hours after it was added.
  The count is kept in Shijhon's database and survives a restart.
- A release that the cleanup took out needs a place again when it is added back, unless
  the same account added it within the last 24 hours: then it still has its place.
- A request takes the places for everything it would add in one step, before it writes
  anything, and keeps them until it is done. This holds for the catalog songs it names
  and for the releases it brings back by using songs the cleanup took out. So a request
  adds all of its releases or none, whatever other requests do at the same time.
- At the cap nothing is written. An app's request is answered with an error that says
  the daily limit of added releases is reached; it is never answered as done about a
  song that is not there. Catalog results are still shown, music in the library plays as
  usual, and a catalog song still plays as a plain stream, which never adds anything.
- A playlist takes its places in the order of its songs. It is published without the
  songs of the releases beyond the room, and says how many were left out. Explicit
  tracks that must all be published fail as a whole instead, with nothing added. A
  playlist import and a music import stop with that reason, keep what fitted, and go on
  from where they stopped when they are retried or resumed later.
- A scheduled refresh that would have no song left is put off. It is not a failure: the
  playlist keeps its songs, its schedule stays on, its page says that the refresh was
  put off because of the daily limit, and the next scheduled refresh tries again.
- A release the cleanup took out comes back for anyone else at once: a request refused
  at the cap leaves nothing waiting.
- Albums a connected agent adds for an account ([agent access](../agent-access.md)) count
  for that account. Those over the cap are not added, and the agent is told how many
  were added and how many the limit left out.
- The Collection page tells each limited account how many releases it has added and,
  at the cap, from when it can add more. An agent reads the same from `get_capabilities`.

## Artist pictures

The catalog artist is the one credited on the artist's songs that Shijhon added,
or else the one artist of that name in the catalog with a release (an album, single or EP)
titled as one of the artist's albums in your library, or with two releases titled as two
of the artist's songs, as singles often are. Shijhon compares these titles with the
catalog's release titles only, not with the songs on those releases. When several artists
of that name in the catalog qualify, none of them is taken. A name also matches with its words in another order ("Utada
Hikaru" and "Hikaru Utada"), but never as part of a longer name, so a credit joining
several artists in one name gets no single artist's picture. An artist without such a
match gets no picture, and Shijhon asks the catalog again a month later.

## Radio and similar artists

Apps start a radio, or show similar artists, by asking the server for similar songs and
similar artists. Navidrome knows only the music in your library: its radio from a song is
the other songs of that song's artist you have, shuffled (with its own Last.fm connection,
songs of similar artists you have too), and it knows nothing of a song, an album or an
artist that is only in the catalog, so its answer for those is empty.

Shijhon answers these requests with what the person's chosen source of similar songs
lists as similar, by one rule for every song, album and artist, whether it is in your library or only in the catalog
(requested by its own ID, or by the catalog's ID of an item in your library). ListenBrainz, on
by default for everyone ([`[listenbrainz]`](../configuration.md#listenbrainz)), lists the
songs and artists its listeners play together, and is the default choice. Last.fm lists
its similar songs and artists for a person who chose it in **Discovery → Settings**
([playlists.md](../playlists.md#discovery-playlists)), asked with that person's key, and
ListenBrainz's lists join it. A person who chose Navidrome's own gets Navidrome's answer.
Last.fm's and ListenBrainz's lists are taken in turn: Last.fm's first song, then ListenBrainz's first, then each one's
second, and so on, each song once. A song's radio is the
songs listed as similar to it, each looked up in your library first, then in the catalog
by its artist and title. For an artist with an album of their own in your library, a
listed song your library has only once under that artist and title, and that Shijhon
wrote from the catalog (a placeholder, or a song of a release it matched), is that catalog
song without a catalog search. Any other is found by the catalog's search, which chooses
the recording; a song you own is then shown as yours when it is the same recording (its
length and ISRC agree). A listed song the catalog does not have keeps its place when your
library has it under that artist and title; it is looked for when the list is made, and
saved by its ID in your library. The song a radio starts
from is named as the catalog names it, and a song in your library that Shijhon wrote from
the catalog (a placeholder, or a song of a release it matched) counts as that catalog song,
so both have one radio. When the catalog does not answer for that song, its radio is made
from its artist and title in your library and saved under those names, never as the
catalog song's, and the catalog song's own radio is made again the next time. Another song
of your library is named by its artist and title in
your library. An artist's radio, and an album's, is the artist's top songs in the catalog
and those of the similar artists, a few of each in turn. A compilation's radio (an album
Navidrome or the catalog marks as a compilation, or one credited to no artist of its own)
is that of the lead artists of its first songs, up to three: their top songs and those of
the artists similar to them, a few of each in turn. A compilation with one performer has
that performer's radio, also when it is credited to a curator. A song for which
fewer than ten
similar songs are found is filled up with its artist's radio. An artist's similar artists
are the ones listed: your library's artist where you have one of that name, the catalog's
artist otherwise. An artist your library names by a joined credit that the catalog has no
artist of, such as "Lumen Vale, Orrin Pike" kept as one artist, gets the radio and similar
artists of those of its names the catalog has, and the sources are also asked for its songs
by its first name.

For a person with Last.fm, ListenBrainz is never waited for. The first radio from an item
is made of Last.fm's songs alone, and ListenBrainz is asked in the background; its songs
are then looked up in the catalog and taken in turn with the saved list's, and the next
radio from that item has both, without Last.fm being asked again. A radio saved before
ListenBrainz was added, or while it was off or not answering, gets ListenBrainz's songs the
same way the next time it is asked for. This background work asks the catalog after the
listeners' requests, and waits, like the rest of the radio, while an app syncs or the
catalog rests after a failure. A radio made with ListenBrainz is made again when the
ListenBrainz token changes. A person with ListenBrainz alone waits for it no longer than
for the catalog.

ListenBrainz has similar songs only for a song's canonical MusicBrainz recording. Shijhon
looks for it in up to three steps, each one request, and stops at the first recording that
has similar songs. First ListenBrainz Labs' lookup of the exact artist and title,
punctuation, accents and capitals aside: as the catalog names the song, without
qualifiers such as "(feat. ...)", and by its first artist alone. With a ListenBrainz token,
then ListenBrainz's own metadata lookup, which matches names more loosely. Then Labs'
recording search for the song's lead artist and title, of whose results Shijhon takes only
one credited to that lead artist with that title (the title without qualifiers), not tried
yet, preferring the one whose credit also names the song's featured artists. A result
marked as another version - live, karaoke, instrumental, a remix, acoustic, a demo and
the like - or credited to a tribute, karaoke or covers act is never taken, unless the
song's own names say the same. The exact
lookup often finds a compilation's or a single's copy of a song with a featured credit,
such as "Daft Punk feat. Pharrell Williams - Get Lucky", which has no similar songs; the
search finds the original. An artist is known by the lookup of a few of its top songs.
ListenBrainz Labs is an experimental service, so its part is optional. After a failure or
a rate limit, ListenBrainz is not asked for a minute (a rate limit for as long as it says,
ten minutes at most). Answers are kept in memory for a day.

A song of a radio that is in your library is your library's own entry; one Navidrome does
not give the person asking takes no place, and the next song of the list comes in its
stead. The others are
catalog songs like those in search results: they play, and are added to playlists and
favorites, the same way. The answer itself adds nothing to your library.

A radio or a list of similar artists is made for a song, an album or an artist in your
library only when Navidrome shows that item to the person asking. One request to
Navidrome, made as that person, says so each time, also when a list is saved; for an item
Navidrome does not show them, the answer is Navidrome's own, and nothing about the item is
sent to Last.fm, ListenBrainz or the catalog. A catalog item whose copy in your library
the person cannot see gets the catalog item's radio.

For a song, an album or an artist in your library, Navidrome's own answer is still used.
When the radio has fewer songs than the app asked for, Navidrome's songs follow the
radio's, none twice and never the song the radio started from. When nothing similar is
known, Navidrome's answer is the whole answer if it comes within `[search] budget_seconds`
(Navidrome can take a minute to ask its own sources), and an empty list otherwise. A library artist's information is
Navidrome's, with its similar artists replaced by the listed ones and Navidrome's own
similar artists after them, up to the number the app asked for; the biography, pictures
and links stay as Navidrome gives them. An artist Navidrome lists too keeps the entry
Navidrome gives the person, with their favorite and rating. The same holds when the app
asks for an artist's information by the ID of one of its albums or songs (Navidrome
answers for that one's artist), or by the catalog's ID of an artist, an album or a song
your library has.

Shijhon saves each list and refreshes it in the background once it is older than
`[search] radio_max_age_days` (a day), so a radio asked for again answers at once and
follows what is similar now. A list with nothing in it is not saved, and is made again the
next time. When an app asks a saved radio for fewer songs than it holds,
`[search] radio_varied_picks` (on) picks them at random from its top: its first 20 songs,
or twice as many as the app asked for when that is more. The lists are in order of
similarity, so the top keeps the picks close to the song or artist the radio is of, while
an app that asks for five songs at a time gets other songs each time.
An app that asks for the whole list gets the same songs in an order that may change. A
song the person is not shown makes room for the next one, and no song comes twice. Off,
a radio's songs are always its first ones, in order.
The first request for an item answers as soon as the beginning of the list, in its order,
holds as many songs as the app asked for and may show the person, or, once the songs have
been looked up for a second, its first ten. It waits for the sources and the catalog no
longer than a search does (`[search] budget_seconds`), and then answers with the beginning
of the list found by then: a song still being looked up keeps its place, and the songs
after it wait for the next request. A song the sources know little of is filled up with
its artist's radio, and making that the first time can take longer than the wait:
ListenBrainz, the only source for someone who chose it, is asked at most once a second,
and each similar artist is looked up in the catalog. So a song's artist's own top songs
are asked for as soon as its radio is started. Once the sources' few similar songs are
known (or that they know none), the first request does not wait for the artist's radio: it
is answered with those songs, then the artist's top songs (after a second of looking songs
up, so that an artist's radio made at once is still answered whole). When nothing similar
is known by the end of the wait, the answer is the artist's top songs. At an add-on, a radio's requests go after a
listener's plays and other requests (also when a listener asks for something a radio is
already fetching: the shared request becomes the listener's), and take a turn only while
half of what the add-on allows at once (its `request_burst`, 10 by default, the half
rounded down) is left after it. A play or a search at the same add-on so finds a turn at
once unless listeners themselves have used up that half; an add-on allowed one request at
a time keeps none back. All radios together look songs up half as
many at once as that, five at most (two for a catalog with no limit of its own), since some
add-ons answer only a few requests at once. The rest are looked up in the background,
after the listeners' requests, and the next request has the whole
list. When an add-on says it is busy, radios look songs up half as many at once until a
minute passes without that. A song still turned away busy is looked up again after the
others, for up to a minute, and left out if the add-on stays busy. Such a list is saved
and shown, and made again on its next request. A radio made again also makes again the similar artists, artist radio or top songs
it is made of when those are past their age, and keeps the old ones when that fails. An artist's page does not wait for its similar artists: the first view
shows none of them (for an artist in your library, Navidrome's information unchanged), they
are looked up in the background, and the page has them from the next view on.

A person who chose ListenBrainz, or whose Last.fm key Last.fm refuses (it answers only
keys whose account has Last.fm Pro), gets ListenBrainz's songs alone, also on the request
that learns of the refusal. Their lists are saved
apart from those made with Last.fm, so nobody without a working key is shown Last.fm's
songs, and a list made without them never stands in for one made with them. With
ListenBrainz off, those people get Navidrome's own answer (empty for music that is only in
the catalog), and so does everyone while `[search] radio` is off. The same holds whenever
the person's first source (Last.fm with a working key, ListenBrainz otherwise) does not
answer, or the catalog does not answer; nothing is asked again for a minute after that.
While an app walks through artist pages or sends a burst of searches, a radio or a list of
similar artists that is not saved yet is not asked for either.
[Privacy and security](../privacy-and-security.md#network) says what is sent to Last.fm and
ListenBrainz.

## Each artist of a joined credit

Some files name several artists in one artist text, such as "Lumen Vale, Orrin Pike" or
"Lumen Vale & Orrin Pike", without the separate list of artists that taggers can add.
Navidrome splits a few separators itself (" / ", " feat. ", "; " and the like) but not a
comma or "&", so it shows such a text as one artist: neither person gets a page or a
picture. With **Each artist of a joined credit** on (the Catalog page, under Advanced
settings, [`artist_lists`](../configuration.md#catalog-and-search); on by default), Shijhon
adds the standard list of artists (`ARTISTS`) to such files when a catalog lists the
song's artists. The artist text the file shows stays as it is.

The list comes from the catalog item linked to the song (a song Shijhon added to
complete an album, say), else from the catalog itself, the other catalogs you name for artist lists,
and the add-ons that are a catalog only (listed apart on the Add-ons page; an add-on that
delivers audio is never asked, since its search can reach a service that acts on it): the
song's ISRC, and only when that
gives no list, a search by title, artist and length with the same rules Shijhon uses to
find a song at an add-on. They are asked at the same time, each at its own pace (the
catalogs at the background check's), and their answers are read in that order: the catalog,
the other catalogs, then the add-ons. A catalog or an add-on that fails twice in a row is
not asked again until the next pass, and until then the lists of the others count without
it (a song none of them has a list for is asked about again later). The catalog's own list
counts also while another catalog or an add-on cannot be asked.

The other catalogs are installed catalog adapters, named in
[`artist_lists_catalogs`](../configuration.md#catalog-and-search) (**More catalogs for artist
lists** on the Catalog page, under Advanced settings; none by default). With the
MusicBrainz adapter installed, `["musicbrainz"]` asks MusicBrainz too, whose credits name
each artist of a song. Such a catalog is used only for these lists, with its adapter's
default settings, so an adapter that needs an account or a token of its own cannot be
used this way. One that is not installed or cannot be built is noted in the log at
startup and passed over; changes apply after a restart.

A list counts only when its names, in the catalog's order, are exactly the
file's text with nothing but separators between them (commas, "&", "and", "x", ";", "/",
"+", "with"). Shijhon never splits a text on its own: "Tyler Quill, The Maker & Kali Fen"
is two artists only when a catalog names "Tyler Quill, The Maker" and "Kali Fen". A
featured artist missing from the text, a name in another script, "Various Artists", two
catalogs that give different lists, or a catalog that names one artist with the whole text
(a band such as "Salt, Ash & Ember") mean that nothing is written, unless only the
catalog in use named one artist and MusicBrainz, as one of the other catalogs, names
exactly those separate artists for the same song or for the same album with its songs in
the same order. Only an add-on's own
list of a song's artists counts, never a credit split on "feat.". When a catalog cannot be
asked, the song waits for the next day, also when another catalog gave a list.

A file without an album artist also gets the album artist Navidrome showed for it (its
artist text), so that the album keeps its ID; a compilation keeps "Various Artists". An
album whose artist text is joined gets the list of album artists (`ALBUMARTISTS`) on every
song, so that it is listed under each person, also when a song has a guest or was given its
own list earlier. That list comes from the album's release in the catalog, else from its
songs when they all have the same list. A release that names the album's artists otherwise
than its songs do leaves the album as it is. Each song gets the list on its own: one that
cannot take it yet is tried again at a later pass, and the others keep theirs meanwhile.

Your imports and Shijhon's own songs get their lists with the setting alone. The files in
your music folder only with **Also fix files in your music folder** on too (the Catalog
page, under Advanced settings, [`artist_lists_library`](../configuration.md#catalog-and-search);
off by default): the folder is read-only for Shijhon in the standard setup, so you also
make it writable ([deployment](../deployment.md#what-shijhon-needs-from-navidrome),
[NixOS](../nixos.md#your-music-folder)); until it is, those files are counted as read-only
and Diagnostics says so. Turning it off gives back the files Shijhon changed there, those
still as it left them, as turning the first setting off does. An album with songs both
there and among your imports or Shijhon's own songs then keeps its list of album artists
on those other songs only, so it is partly listed.

Shijhon writes only the lists and that album artist; every other tag stays as it was. The
new file is a copy made beside the original under a hidden name, with the original's
permissions and owner, and it takes the original's name only once it is complete, so its
modification time changes. With Navidrome's `RecentlyAddedByModTime` on, such songs move up
among the recently added. The files of an album are written together, then Navidrome scans
their folder once, and Shijhon checks that each song kept its ID and its album and that
each artist is listed; a file for which that is not so gets its original back. Once no song
credits the joined artist any more, Navidrome drops it, with any star or rating it had.
Shijhon leaves a file alone when it is a link or has other links, lies on another disk than
its own folder, cannot be written or would get another owner, is in a format whose tags it
cannot write (or Matroska), or already lists its artists or has MusicBrainz artist
identifiers. Your [music imports](../music-imports.md) are given their lists as they are
published (see
[there](../music-imports.md#each-artist-of-a-joined-credit)), Shijhon's placeholders as
[below](#placeholders-of-joined-credits).

Shijhon looks at such songs in the background, a few minutes after it starts and then
every 6 hours, one at a time with a short pause. A song without a list, with differing
lists, or whose file cannot take one, is looked at again after a month (a week for a file
that could not be written); when a catalog could not be asked, the next day. Turning the
setting off takes the lists out of the files Shijhon changed, for those still as it left
them; a file changed since stays as it is, also when the setting is on again.

To see what it would do before it writes anything, start Shijhon with
`SHIJHON_ARTIST_LISTS_REPORT=1` in its environment: a few minutes after it starts it then
logs once how many songs would at most get a list, by source, and why others would not,
and writes nothing (a file can still turn out not to take its list when it is written).
The credit repair then asks the add-on catalogs nothing and retags no downloaded audio
either. What an earlier stop left
half done is still put right.

### Placeholders of joined credits

A song or album credited to several artists ("A & B") names each of them in its
placeholders' tags when the catalog lists them. When the catalog's answer does not list
them, Shijhon asks for them in the background after a start and every few hours, and
rewrites those placeholders in place (their IDs stay); while **Each artist of a joined
credit** is on, downloaded audio is tagged anew the same way, unless it was played within
the last hour. When the catalog cannot say, and **Each artist of a
joined credit** is on, the other catalogs named for artist lists and the add-ons that are
a catalog only are asked as for your own files ([above](#each-artist-of-a-joined-credit)).

## New releases

Each person can follow their artists on the dashboard's **New releases** page. It is off
until they turn it on, and it applies to their account alone.

Shijhon follows the artists whose affinity in the person's
[taste profile](taste.md#the-profile) is at least 1.0, which takes about one song
favorited by hand, a recent play, a favorited album or two favorited songs, and the
artists they set to Always follow. If fewer qualify, the strongest 25 are followed. Stop following always wins, and a hidden artist, or
one rated one star while rating steering is on, is not followed automatically. "Various
Artists" and similar names are not followed. The check computes the profile first when it
is more than 12 hours old.

Once a day, and right after it is turned on, a background check takes each followed
artist's releases as the artist's page shows them. For several catalog artists of one
name it is the one whose releases share the most titles with your library, as on that
page. The check uses the discography saved for the page when it is less than 20 hours
old. Otherwise it asks the catalog, which is a search and one list of releases for an
artist, at the pace of the background check and after the requests of people who are
listening. The answer is saved as the page's discography, so the page opens at once
afterwards. One check asks about 150 artists at most
([`new_releases_artists_per_day`](settings.md#catalog-and-search)): first those set to
Always follow and those it has not looked at for a week, then the strongest, so someone
who follows more is covered over several days. When the catalog fails or asks for a rest, the check ends, what was
saved stays, and the check is tried again an hour later.

A release is new when it came out in the last 30 days
([`new_releases_days`](../configuration.md#catalog-and-search)) and the artist's page would
add it to your library's albums: one card per album by the edition rules, and none for an
album you have. A date without a day counts as the first of its month, and a release
dated by its year alone is never new. A release announced for a later day shows from
that day on.

Each check ranks the saved releases ([how](taste.md#new-releases)) and keeps each one's
score and a one-line reason. In your apps, the strongest come first in the list of newest
albums (`getAlbumList2` with `type=newest`, in JSON and XML): at most 20 with a score of
1.5 or more and at most 2 per artist, best first, counted after the releases your library
shows drop out. When fewer qualify, the best five ranked releases appear with the same
artist limit. Navidrome's own list follows. The dashboard shows followed artists and the latest
release for each. Agents can read the ranked list with `get_new_releases`. They are catalog albums like those in a search: they open, play and take
favorites the same way, and nothing is written to your library until you use one. The
list is answered from what the check saved, so an app's request asks the catalog nothing.
Pages count the releases shown first, so no album repeats or goes missing between pages.
A release leaves the list once it is in your library, where Navidrome lists it itself, or
once it is older than the 30 days. When another account added the album and your library
does not show it, the release stays in your list and opens that album.

The followed artists, the releases found and their ranking are kept per account in
Shijhon's database, with the person's Always follow and Stop following choices. Other
accounts never see them, and turning the feature off removes all but those choices.

## Accounts for sound analyzers

An account named in
[`[placeholders] real_audio_accounts`](settings.md#top-level-server-navidrome-placeholders)
([overview](../how-it-works.md#accounts-for-sound-analyzers)) sees only songs whose audio
is in your library. Shijhon adds nothing for it:

- Lists, searches, albums, artists, playlists, favorites and play queues leave out
  placeholders and catalog results, and their song counts and lengths count only what
  remains. Albums and artists without such songs are not shown, and albums are not shown
  complete.
- Playing or downloading a placeholder or a catalog song answers "not found". It never
  starts a download from your add-ons, and nothing is added to the library. Downloaded
  audio plays from the library as usual.
- Sharing and the jukebox are off for that account, as when they are off in Navidrome.
  Share links it made earlier that hold songs without real audio answer "Share not
  found".

## Completing albums you own part of

- Albums partly in your library are matched against the catalog when an app first shows
  them, when a search or an artist page shows them, and by the background check. The
  background check runs while **Complete partly owned albums** is on (`[fill] enabled`):
  it goes through the whole library, most recently added albums first, one album at a
  time and never while an opened or shown album waits, with about one catalog request a
  second, and then looks again every six hours for new albums and for matches whose wait
  is over. Matching writes only to Shijhon's database.
- A matched album is shown complete, with the complete album's song count and length,
  also in album lists and search results
  ([`complete_lists`](settings.md#fill)). Nothing else Navidrome says about your own music
  is changed, and your files are never modified unless you turn on **Also fix files in
  your music folder** ([above](#each-artist-of-a-joined-credit)).
- Its missing tracks are written as placeholders into the same album only when someone
  first uses the album or one of those tracks: a play report, a favorite, a rating, a
  playlist entry, the saved queue's current song, a bookmark, a share or a download.
  Nothing else writes them: no view, search, artist page or background check. These songs
  count for nobody's daily cap ([above](#the-daily-cap-on-adding)).
- When several releases fit an album, or the one that fits numbers its tracks differently
  from your files, Shijhon picks the most likely: the release with the most of your tracks
  at their own track numbers (or with their ISRCs), then the one with your album's exact
  title, its year, and its clean or explicit kind, then the one the catalog lists first.
  Its tracks keep the release's numbers, even where one of your files has the same number.
  The Library page says on each completed album whether Shijhon chose its edition among
  several.
- Two added songs never share a disc and track number, whoever chose the release: the
  matcher, an administrator's Change edition or an app's use of a catalog song. Only an
  owned song's number may be shared, where the release's numbering is kept.
- When the release Shijhon prefers fails one of these checks (its track list could not be
  read in full, it lists its tracks without numbers in another order than your files, or
  it has two tracks to add at one disc and track number), the other releases that fit are
  tried before the album is left without a match.
- Some albums are not completed. When your tracks are only on releases with other titles,
  such as a compilation, or when no release that fits passes those checks, the album has
  no match. Such an album is checked again after seven days, after the matching rules
  change, or when your files' metadata changes. When the preferred release is a larger
  edition (deluxe, expanded, bonus) and your tracks run without a gap, the album is
  complete as it is, and nothing is added to it. A catalog track list that could not be
  read in full is tried again by itself, after an hour and then twice as long each time,
  up to 30 days ([`retry_hours`](settings.md#fill)). An album found complete is matched
  again when its number of songs changes, and when its songs changed once it is looked at
  again, a week or more after it was found complete (up to 50 such albums a run of the
  background check, so a large library is looked at over many runs).
- An album that is not completed has no edition to choose: the Library page offers
  **Check again** for it (and **Complete again** after Don't complete), but no edition
  choice and no Don't complete. To complete it by hand, add its missing songs to the
  library.
- An album without a match shows only your songs, and searches and artist pages show the
  catalog's versions of it beside it, which play. An album whose match failed, and a
  complete one, hide them.
- Completing some albums would mix two albums, and they wait under **Needs a look** on the
  Library page: the release is already in the library as another album (a catalog album
  someone added, or another album of yours completed from it), another album of yours with
  the same name has a match of its own, or Navidrome made the added songs an album of their
  own after its scan. In the last case Shijhon takes the songs out again at once and does
  not try again by itself. Such an album shows only your songs until an administrator
  chooses **Check again** or **Don't complete**.
- If original files disappear from a completed album, **Needs a look** names the missing
  songs. **Replace missing songs** adds catalog tracks only where the same recordings still
  occupy the same positions on that edition. Automatic replacement requires the same gaps
  on two checks at least an hour apart and confirmation of the entire track list. Existing
  songs keep their IDs. **Keep as is** stops replacement until you choose **Review again**
  under **Not completed**.
- **Don't complete** leaves an album with only its own songs. It is not matched again
  until **Complete again**, and searches and artist pages no longer show any catalog album
  of its name and artist beside it, whatever its edition (several editions of one year
  with other track counts, clean and explicit ones), so apps never show two albums of one
  name. A catalog song of such a release that an app still lists is refused when it is
  used, never added, also when the album's files say by now that every track is there.
  Songs already added to the album are taken out first, by the cleanup's rule: only when
  nobody has used any of them, by Navidrome's usage records read at that moment and again
  once the files are gone. Otherwise nothing changes. Their old IDs, and those of songs the
  cleanup took out of the album before, do not bring them back.
- **Change edition** completes an album from another release that fits it, one of those
  its match considered. Nothing of the chosen release is written ahead of use: the album
  is shown complete with it, and its songs are added when someone next uses the album or
  one of them, as for any completed album. Once songs were added, Shijhon first takes them
  out by the cleanup's rule, as Don't complete does; if anyone has used one of them, the
  album stays as it is, with every song. Other albums of yours whose songs are all on the
  chosen release become its parts, and one that was a part of the old release only is
  matched again by itself. An edition change that an earlier version of Shijhon left
  unfinished (it added the chosen release's songs at once) is still finished by Shijhon:
  at its next start, and after a failure three times more (after one minute, ten minutes
  and an hour); if that keeps failing, the album's songs are added when one of them is
  next used, and the Library page says so meanwhile.
- For an album songs were added to, both actions need Navidrome's usage records (the
  [usage export](../deployment.md#the-usage-export)), as the cleanup does. The Library page
  shows why they are not offered for an album once Shijhon knows that an added song was
  used: a stream or download it served, saved or imported audio, a save in a collection,
  or a use an earlier check saw. A use that only Navidrome's records show so far is found
  when the action runs, and the album then stays as it is.
- The song IDs of the old release can still be in an app. Shijhon looks at the requests
  that record a use on a song: a favorite, a rating, a play report, a playlist or queue
  entry, a bookmark and a share. A request for an ID that no song has is answered "not
  found": an old ID is no use of the chosen edition, and nothing is added for it. Once
  the chosen release's songs are added, a request goes on where a song has that ID again:
  Navidrome gives a song of the chosen release the ID the old release's song had when
  both are in the album under the same disc, number and title. That is Navidrome's own
  rule, and it does not compare the recordings: a song that differs between the editions
  under the same number and title (another mix, a clean version) keeps the ID, and with
  it any favorite, rating or playlist entry made for that ID from then on. While the
  removal is under way, or an edition change an earlier version left unfinished is being
  finished, the request waits for it, at most as long as a request for audio may wait
  ([`max_wait_seconds`](../configuration.md#delivery)), then is answered with an error to
  try again later. None of these requests is passed on while the ID is no song,
  nor when Navidrome cannot be asked whether it is one (the answer is then to try again
  later): Navidrome would record the use on a song that is gone. Shijhon keeps these IDs
  for as long as no song has them, since Navidrome keeps the missing songs too.
- Everything else is Navidrome's to answer for such an ID, with its own errors: a
  stream, a download, a transcode, the jukebox, a view, and taking a favorite or a rating
  back, which records no use and must stay possible. The requests of an account without
  access to Shijhon's library are Navidrome's altogether, as all its requests are.
- Owned files of one release can form several albums (a song tagged "Album", five tagged
  "Album (Remastered)"). The release completes the album with the closest title, then the
  one with the most of your songs, whatever order they are matched in. The others whose
  songs are all on it are its parts: their songs play for their tracks in the completed
  album, and the Library page names them on that album's row instead of listing them.
- Using a catalog release also checks for an existing album of the same artist and
  title, even if an earlier check found no match. When exactly one eligible album fits
  every owned recording, Shijhon adds the missing tracks there and keeps your files and
  song IDs. Apps do not get the same album twice: when your album of the same name is
  the release's album but has a recording the release does not (your live version of a
  song, say), the release's songs your album lacks are added into it, beside your own,
  with the release's track numbers. It is the same album when they share a song; sharing
  none, when their years and covers do not clearly differ (a second disc on its own).
  Another album of the same name - another year, or clearly another cover - and another
  edition ("Deluxe Edition") are added as albums of their own, unless Navidrome would put
  the release's songs into your album (the same album artist, title and release date).
  When several albums fit, or the album cannot take the release (an administrator chose
  not to complete it, it needs a look or is completed from another release, it is shown
  complete with another edition, or - for an edition of another name - its files say
  every track is there), nothing is added and the use is refused.
- When the cleanup took added songs out of an album, a use of one of their old IDs adds
  them back with the same IDs only while that release is still the album's edition; the
  album is then shown complete with the release exactly as the cleanup's record of it
  has it. After Change edition to another release, or Don't complete, such old IDs add
  nothing back. After Change edition to that very release they still do, as long as the
  cleanup's record has the songs and places of the release as the catalog lists it then;
  otherwise the release's songs are added anew on the album's next use. With
  completing albums switched off, an old ID still adds its songs back to an album, unless
  an administrator chose not to complete it.

## Track lists read again

A release in your library keeps the track list the catalog had when it was added. After
its albums, each run of the background check reads the lists of some of these releases
again, both catalog albums you added and the releases whose songs were added to complete
your own albums.

- Each release is read about once a month, and once a week while it is new, which means
  that its release date lies ahead or no more than two months back. A release is first
  read that long after it was added. A run reads only a share of the releases that are
  due, so a large library is spread over many runs, and each request waits its turn in
  the background check's pace.
- A track the catalog has added since becomes a placeholder in the same album. A song
  that has no audio yet gets its length when the catalog corrected it: silence of that
  length under its own tags, and the recording that plays for it stays. Its ID,
  favorites, ratings, plays and playlist entries stay. A song whose audio is saved keeps
  its length. This is checked again right before the song is rewritten, so audio saved in
  the meantime keeps its length too.
- Nothing else about a song changes. Its title, artists, ISRC and explicit mark stay as
  they were written, and it keeps its disc and track number, also when the catalog lists
  it differently now. The Library page counts such differences as left as they are.
- A new track is added only where no song of the album is, so a track the catalog puts
  between two others is left out.
- A track the catalog lists under a new ID is still the song your album has. A new track
  with the ISRC of a song of the album, or with its title where no ISRC tells them apart,
  is not added a second time.
- Nothing is removed. A track the catalog no longer lists stays, and so does a release
  the catalog no longer has.
- Your own files are never changed, and a song with downloaded, kept or imported audio
  keeps its file and its tags. A new track with the title of a file you added to the
  album yourself is not added beside it.
- In an album you own part of, a track list the catalog could not read in full changes
  nothing. Neither does one without track numbers that lists the songs in another order
  than the album has them. When original files disappear, only the missing songs can
  be replaced as described under **Needs a look** above.
- When the catalog fails, nothing changes, the catalog rests as after a failed match, and
  the releases wait for a later run.

The Library page says how many releases have had their track list read again, and what
their latest readings added, corrected and left as it is. These are not totals over time:
a release's next reading replaces its numbers.
[`[fill] refresh_track_lists`](../configuration.md#fill-and-cleanup) turns this off.
Releases added from another catalog than the one in use are not read again.

## Saved sign-ins and password changes

The overview is in [privacy and security](../privacy-and-security.md#the-dashboard).

Playlists and Downloads act as you with Navidrome's own salted token and salt from your
latest sign-in to the dashboard or of a connected agent. Shijhon saves them in its private
database with that sign-in's token epoch, and Navidrome checks them each time they are
used. On the dashboard only a form saves the Downloads copy: **Prepare audio** at the first
use, **Connect downloads**, or **Prepare audio**, **Resume** or **Retry** after Navidrome
refused the copy or your password changed. While songs are being prepared, such a form
keeps a copy Navidrome still accepts. Opening a page saves nothing. A connected agent with
the Downloads permission saves the copy when it prepares, resumes or retries audio
preparation, and then takes up the latest saved sign-in whenever it is another token than
the copy, which pauses unfinished preparation until **Resume**.

Navidrome gives the same refusal for an old token while its limit on failed logins holds,
so the pages say to try again in a minute, or to sign in again if you changed your
password. That limit counts the failed logins of your username from Shijhon's address (5
within 20 seconds by default), so checks of an old token can make Navidrome refuse your new
one for a short while. It does not stop a sign-in to the dashboard or while connecting an
agent, which goes to Navidrome's own sign-in. To spend as few failed logins as possible,
Shijhon sends the checks of one token to Navidrome one at a time, so that after a password
change the first refusal stops the others, and it does not offer a refused token again for
a minute. It keeps two tokens of an account, the saved sign-in and the Downloads copy, and
work under way may still use the token it began with. It takes up a sign-in known to be
from after a password change without offering the older copy first, also for a song whose
preparation has already begun. When Navidrome doesn't answer a check, the checks waiting
with the same token get that answer for a few seconds instead of each asking, and no check
waits more than half a minute for its turn or a minute for Navidrome's answer. These pauses
are kept in memory only, so a restart forgets them.

Navidrome raises a number for each account, its token epoch, whenever the account's
password is set, also when an administrator enters the same password again, and includes
it in its answer to a sign-in. When a sign-in here, on the dashboard or while connecting an
agent, shows a higher epoch than the account's previous one, Shijhon ends all the account's
other dashboard sessions in the same step that saves the new sign-in. A request an old
session sent just before that step takes up nothing of the new sign-in, and a sign-in made
with the old password just before the change makes no session and saves nothing. Until
that next sign-in, older sessions stay signed in, although Navidrome refuses their saved
sign-in. The comparison needs an earlier sign-in's epoch, so an account's first sign-in
after Shijhon began recording them ends no sessions. With a Navidrome version that reports
no epoch, a password change ends no sessions. `shijhon saved` neither shows nor clears the
recorded epochs.

A sign-in whose epoch is lower than the account's previous one is from before a password
change that a later sign-in already showed, or Navidrome was restored from a backup.
Shijhon asks Navidrome whether it still accepts that sign-in's session token, which
Navidrome does only while the token's epoch is the account's current one. If it does,
Navidrome was restored: the lower epoch is kept for the next comparison, and no session
ends. If it doesn't, the sign-in makes no session and saves nothing, and the page asks you
to sign in again with your current password. A restore can also bring Navidrome back to the
epoch Shijhon recorded last, undoing a password change that no sign-in here had shown yet;
the next sign-in then looks like one with the same password and ends no sessions.

**Forget my playlist settings and imported history** deletes the saved sign-in and the Downloads
copy and disconnects Downloads, also if they were never used. **Disconnect downloads** is
offered while Downloads hold a copy, also one Navidrome refuses, and only
**Connect downloads** connects them again. While songs are being prepared it is refused,
and the page says to cancel preparation and wait for the current songs first. It never
waits for Navidrome: while Navidrome can't confirm your account, the Downloads page offers
only the disconnect, which works with your signed-in session alone.

While Navidrome can't give its Last.fm key, a new Last.fm username or a switch to
Navidrome's key is not saved, and other saves keep the key saved from Navidrome. A key
never moves from one source to the other: a switch to your own API key keeps only a key
you enter with it.

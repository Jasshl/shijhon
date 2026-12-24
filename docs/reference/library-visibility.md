# Library visibility in apps and the native website

The active personal library controls OpenSubsonic library browsing, synchronization
and shuffle, and the Navidrome 0.65.0 website's native music lists. Each account has one
built-in library, Your library (`collection/policy.py`, `levels`). It holds, per song, the
account's hand choice on the Collection page where there is one, and otherwise:

- every song of an album the account keeps as an album: one with one of its imports
  (shared originals count for everyone until import ownership is reviewed; a song an import
  of theirs was linked to), an album it favorited in Navidrome, an album of its explicit
  adds (`collection_reasons`, `add`), and an album with a song it added by hand;
- every song it favorited, on its own.

A favorited artist brings no song in. A hand removal leaves a song out whatever brought
it in. The account's album-list setting (`collection_preferences.album_list`) decides
which albums and artists the lists show while Your library is in use: with `whole`, the
default, the albums kept as albums, and the artists of those albums together with the
favorited artists (each by its own ID, also one credited only on a compilation's song or
as a collaborator); with `any`, every album and artist with a song the library holds. An
album's count is the songs the library holds of it, and a partly owned album's is its
complete count as on its album page. Songs lists hold every song either
way. Optional custom libraries contain hand choices only, each hand-added song bringing
its album: a copy is a snapshot of its source. Browsing or editing another selection does
not activate it.

The reasons are each account's own, kept in Shijhon's database with their time
(`collection_reasons`, `collection/reasons.py`, `collection/history.py`): a `star` or
`unstar` Navidrome accepts through Shijhon counts at once; the account's favorites are also
read as that account at most every five minutes while it reads library lists, with
`getStarred2` of the library's `musicFolderId`: with an app request's credentials, or with
the account's native sign-in (its user name and JWT, sent as a form so that no request
line carries it) on the native website and the Collection page. The first read is waited for, up to five seconds. The `getStarred2` answer (XML, without DTDs or
entities, up to 256 MiB) is read as it arrives, keeping IDs and the artists' entries, and
counts only once it has come whole: a cut-off, refused or malformed answer, or a favorite
without an ID, changes nothing and is tried again soon. A read is bounded as a whole (30
seconds, its credentials kept no longer), two run at a time and at most sixteen are
admitted; others are read at a later request. A favorite taken back takes its reason
away. An artist starred through Shijhon counts at once, and a read with that star's own
credentials fetches its entry in the background, so no request waits for it or for its
retry (the artist may show one request late). Every hour, the artist favorites and entries
of an account are removed when Navidrome's own error names the account as not found; any
other answer, a bare 404 included, keeps them. An import's published songs are written
with its publication.

Adding an album in **Search catalog** or through the agent tool `add_to_library`
records an `add` reason once Navidrome shows the account the album. It records
the catalog release, by its ref, and the album Navidrome showed (`collection_reasons.item`,
`album_id`). It keeps that album however the library index holds its songs, also an owned
album that has every song of the release. Adding songs or albums on the Collection page is
a hand choice instead (a `hand` reason, below). Activity is still recorded for catalog
songs, after Navidrome accepted the request, but brings nothing into a library: it fills
the Collection page's **Not in this library**, and `scrobble` and `reportPlayback`
(starting or playing a song) its **Recently played**: catalog songs Your library does not
hold, by the time the app gave for the play (`collection_history.played_at`, 90 days), the
last played first. The apps' own `getAlbumList` and `getAlbumList2` with `type=recent` or `frequent` stay
Navidrome's, by plays, whatever the library holds. Activity is `scrobble`, `reportPlayback`, `star`, `setRating` above 0, `createPlaylist`,
`updatePlaylist` (`songIdToAdd`), `createBookmark`, `createShare` and `download` (when
audio is sent); the native website's playlist additions; the songs of a playlist Shijhon
publishes for the account; and the catalog songs of a playlist whose audio the account
prepares on the Downloads page. Up to 500 distinct songs of an app's or the website's
request are confirmed with the caller's own `getSong`; a larger request, an app request
whose confirmation failed and a preparation (in its batch's transaction) are kept in
`collection_pending`, with what they were (an add, a play and its time), and recorded from
Shijhon's placeholder ledger beside requests (`CollectionRequests.drain`, at once and then
every minute). A set that fails is retried item by item; an item that fails waits a
minute, doubling each time up to an hour, and is due again at once when Shijhon starts or
the same action comes again. `stream`, transcode decisions, play queues, fetching ahead,
browsing, searching and album pages record nothing. A hand choice on the Collection page
is kept as a choice (and its time as a `hand` reason), never as activity.

The library index is prepared and refreshed in full with Shijhon's service account
(`[navidrome] user`, `collection/reader.py` `ServiceLibrary` and `SourceRefresh.run`), so
that apps get their lists with nobody signing in. Every 30 seconds Shijhon reads
Navidrome's scan status and the configured library's record (its last scan and counts).
A library without a complete snapshot (a first start, a new library, a Navidrome taken
over) is prepared at once, also while Navidrome's first scan runs (tried again at that
pace while the growing library refuses a read), and again as soon as that scan ends.
Once a scan has ended and the record changed, the library's songs changed since the last
refresh began are read, newest first by `updatedAt` (at most 10,000): a change only inside
the placeholder folder, or imports added or changed in the music-import folder (when
music imports are set up; both at the library's root), is Shijhon's own (placeholders
join the lists from apps' requests, below; imports refresh the index themselves) and
waits up to an hour; any other change - a song added, changed or gone missing elsewhere,
an import deleted, or counts that changed with no song changed - is read once a look saw
no new change, at least 60 seconds after the last read ended (or twice as long as that
read took, whichever is longer), and at least every five minutes while changes go on:
usually about a minute after Navidrome's scan. Each read logs its reason and duration.
Telling them apart by where the songs are, rather than by which scan found them, cannot
take a scan of someone else's music for Shijhon's; a file someone puts into Shijhon's own
folders waits for the hour. What was last seen is kept in `library-source.json` in the
state folder (for that library ID and the library's creation time), so a start reads the
library again only when it changed meanwhile (once, 30 seconds after the start, when
nothing was kept). The native website's requests only remember the caller's native
bearer, for its own reads; a dashboard sign-in and **Refresh music** refresh at once with
the service account (one asked for while a refresh runs begins right after it). A
failed preparation is tried again after 30 seconds, doubling up to ten minutes, and at
once when Navidrome answers again or a scan ends. When Navidrome refuses the service
account's credentials or its admin rights later, the last snapshot keeps answering and
the Collection page says so. The index holds structural fields only, read in pages of the configured library,
so whose reads fill it changes nothing in it: what each account sees stays decided per
request, by its own current grants and library choice. A refresh that finds nothing
changed keeps its snapshot, and no list is prepared again. After a new snapshot, lists
keep answering from the facts they were built with while their refresh runs; a list being
built when it arrives is published all the same and refreshed next.
Placeholders Shijhon writes later (commits,
fills, imports, restores) join it from apps' own requests (`collection/written.py`): a
verified library read looks, at most every ten seconds and two seconds after it is
answered, for placeholders the index lacks (one local query); when there are some, those songs are read with that request's
Subsonic credentials (`getSong`, four at a time, at most 500, within two minutes) beside
the request and added to the last complete snapshot in one transaction, in its
generation, as one recorded addition. Only songs whose placeholder - of a release not
being taken out - is still recorded when that transaction writes are added: a song whose
record went is skipped, never taken for an original. A refusal of the caller's
credentials or access, or another failure, stops the addition; only songs Navidrome says
it does not have are not asked for again (for 30 minutes). Each set of cached query facts
records the libraries its binding declares and the last addition it holds, and takes in
the recorded additions it lacks before it is read (also after a stop between the two);
every cached list is marked for a refresh beside its next request, which it keeps
answering. Nothing
is prepared again from nothing, so apps see no "indexing" answers. One addition runs at a
time and at most one a minute, so a bulk write is one addition. Provenance comes from Shijhon's placeholder records, never from Subsonic
paths; tags and roles only the native API describes come with the next full refresh.
Deliveries and reverts keep song IDs and need no addition. A catalog track remains catalog music after its placeholder receives real
audio. No selection moves files, changes native IDs, edits playlists or queues, or
deletes favorites and listening history.

## Collection rules

These less common rules add to [Your collection](../collection.md).

The upgrade to schema 52 made Your library of the three earlier built-in libraries. Hand
choices carried over; where those libraries disagreed, the one the account's apps used
decided (All for an account on a custom library). What the apps showed then that Your
library does not hold went to a custom library, **Earlier additions**, made only for
accounts that had such music: what any of the three libraries showed, also an album that
leaves the albums list while a song of it stays. Changes made in the removed libraries
moved to Your library, so Undo still works; one not finished in a library the apps did not
use stopped. Earlier additions keeps nothing from the cleanup
(`collection/retention.py`, `EARLIER_ADDITIONS_KEEP`); music taken out comes back when
it is used. Its **Most played and liked** sort counts what Shijhon knows of each
album: its songs played (one each, as only a song's last play is kept), a favorite song as
two, the album favorited as four and its artist as two, then the latest play
(`collection/repository.py`, `LIKED_SONG`, `LIKED_ALBUM`, `LIKED_ARTIST`). Accounts on a removed library use Your library, and a custom
library in use stays in use. Catalog albums carried over at the upgrade to schema 24 that
the server's operator gives to an account ([upgrades](../deployment.md#upgrades)) join its
Your library as explicit adds.

The Collection page reads the library index above; each account sees in it what
Navidrome lets that account access. **Refresh music** updates it at once, in bounded
background pages. Browsing continues on the last complete index if a refresh is
interrupted. Personal library choices survive metadata cleanup and adding the music back.
Original and catalog origin are tracked per song, including partly filled albums;
downloading a catalog track does not turn it into an original import.

Catalog music someone added explicitly, favorited (the song, or its album: any account's
current favorite in Navidrome, also one made before a fill or by an account Shijhon has
not seen) or chose by hand in Your library or a custom library, and catalog songs an
active import is linked to, keep their library metadata from unused-release cleanup. Downloaded and kept audio (**Saved
audio** on the Cleanup page) has separate retention settings.

## Reads covered by the adapters

| Surface | Selected library behavior |
| --- | --- |
| OpenSubsonic `getAlbumList`, `getAlbumList2` | Filter before paging; return exact `X-Total-Count` and selected album counts/duration. A partly owned album carries its complete counts/duration, as on the album page, while all its original songs are selected: before its fill those of the matched release, while its original songs are still the ones the match found, after it Navidrome's for the whole album, whose added songs need not be selected. With `type=newest`, an account that follows artists gets its [new releases](../how-it-works.md#new-releases) first, as catalog albums: they count before the selected albums for paging and in `X-Total-Count`, and a release in the library stays among them only while the selection hides its album. |
| `getArtists`, `getIndexes` | The artists of the selected albums; with the `whole` album list, also the account's favorited artists. |
| `getArtist` | Every native album the caller may access, independently of the active library; retain catalog discovery supplements. Partly owned albums shown complete carry their complete counts/duration, as on the album page. |
| `search2`, `search3` | Apply the selection to local matches, including empty-query synchronization; retain separate catalog discovery. Album entries carry complete counts/duration as the album lists do. A catalog song or album whose library copy the selection hides stays among the catalog additions, once, and opens or plays that library copy without adding anything. |
| `getGenres`, `getSongsByGenre`, `getRandomSongs`, `getScanStatus` | Selected genres, songs, shuffle candidates and song count. |
| `getAlbum`, album `getMusicDirectory` | Complete album tracks and matching counts/duration, independently of the active library. Matched partly owned albums also show their missing catalog tracks before preparation. |
| Artist `getMusicDirectory` | The artist's albums of the selected library, then the catalog's releases of that artist the library lacks. A release in the library whose album the selection hides stays among them, once, and opens that library album. A partly owned album carries its complete counts/duration under the same condition as in the album lists. |
| Native `/api/song`, `/api/album`, `/api/artist`, `/api/genre`, `/api/tag` | Filter library lists before totals, paging and random selection. Explicit album details and their song pages retain the complete native album. |
| Direct song IDs, explicit native ID references, playlists, queues, favorites, scrobbles and media | Retain native access rules and contents independently of the active selection. |

JSON, XML and valid JSONP callbacks retain complete native album and artist details.
Catalog expansion and complete counts before preparation are available for JSON and XML
GET requests. HEAD and JSONP describe the native album or artist, or the selected album
list or search, without them; HEAD sends no body. Its `Content-Length` is that
representation's, so for an album list or search showing complete counts it can differ
from the JSON or XML GET's. Other HEAD reads describe their corresponding GET
representation. An unsaved item is not an unauthorized item.
Navidrome remains the authority for every user's current library grants. A person
without access to Shijhon's configured library gets ordinary upstream answers for their
other accessible native music, without catalog or collection work.

Artist indexes list selected album artists, matching Navidrome, and the favorited artists
the album-list setting adds, all of them. A favorited artist is listed for as long as
Navidrome has its entry in the library's music folder, credited on a song there or not
(owner's decision, 2026-12-10): the last read of the account's favorites keeps that
entry (`collection_artist_stars`: name, sort name, roles and the time it was favorited)
and the list shows it, also where the account reads that folder beside others. The native
website's artist list adds such artists after Navidrome's own rows, by name; its count
sorts list them too, counting none, and its role and `starred` filters apply to them (a
role as Navidrome gave it to the artist). A favorite
with no entry yet is listed from the next read. Partial OpenSubsonic artist album counts use `[navidrome] artist_participations`, which must match
Navidrome's `Subsonic.ArtistParticipations` setting ([configuration](../configuration.md)).
Native participant-role filters and main-credit statistics use the selected tracks.

## Accounts that get real audio only

For an account named in `[placeholders] real_audio_accounts`, the selection is not a
personal library: it is every song whose audio is in the library - original and imported
files, and placeholders whose delivered audio is in place - read with the placeholder
records in the same snapshot. The same adapters apply it, also to `getAlbum`, `getArtist`
and album `getMusicDirectory`, which then hold only those songs and count them; an album,
artist or folder without any gets Navidrome's own "not found". No complete counts are
added. Such a list waits up to 30 seconds (instead of eight) for its first query
generation before answering that it is being prepared. Answers these adapters do not
page - playlists, favorites, play queues, bookmarks, shares, similar and top songs, now
playing - leave out the other songs and the albums and artists without real audio, and
count the rest.
Any other ID (a placeholder, a catalog item) is sent to Navidrome as one it does not
have. Audio requests are Navidrome's own files, never the add-ons'. Not even another
library's `musicFolderId` sends such an account past these adapters. Sharing and the
jukebox answer as Navidrome does while they are off; a link of a share the account made
earlier that holds a song without real audio (or a stream of such a song that one of its
shares holds) gets Navidrome's own answer for a share it does not have. The native
website is not covered.

## Complete query generations

Navidrome's native filters cannot join an external per-user collection. Shijhon keeps
bounded, caller-authenticated enumeration generations in a private disposable SQLite
cache. Each generation binds the immutable caller, current grants, normalized query
and complete source-index generation. Native annotated answers are private to that
caller. Shared structural metadata never supplies another person's annotations.

The adapters intersect current permissions and the shared collection predicate before
counting and paging. Counts and rows share a SQLite read snapshot; a multi-kind search
uses one snapshot. Changing the active library or its membership reuses candidate data
and re-evaluates the predicate without fetching the library again.
Query keys retain the order of repeated values, preserving native first-value filters
and genuine multi-value parameters.

Direct album details, album directories and artist details use a fresh
caller-authenticated native answer with all tracks or albums. Opening them does not
enable songs or change a profile. Their complete counts can differ from selected
counts in REST library listings; a partly owned album has the same complete counts in
both while all its original songs are selected. Folder details still use the selection
SQL in one read snapshot.
Answers retain fresh ratings, favorites and track annotations.

Native album-list entries retain complete album metadata while selection controls
which albums appear. This keeps Navidrome's shared album cache consistent with the
album page, including when a list finishes loading after the detail response.

Navidrome 0.65.0's genre-song ordering has ties that can change with the requested
page size. Partial selected genre lists retain the complete indexed upstream order
before paging. When every candidate is selected, Shijhon returns the exact native
request's body after checking its actual song IDs in the same policy snapshot.
A search whose native answer for a kind fits in one source page (fewer than 500 entries,
or none) is that complete result: the selection applies to it directly, in the search's
one snapshot, so it waits for no background query generation and none is kept or
canceled. Only larger results and empty-query synchronization are prepared.

Source requests use the original caller's credentials. The shared provenance scan uses
pages of at most 500; private native query transport uses at most 5,000 rows per read,
a 32 MiB body limit and two concurrent reads globally. REST query pages remain at
most 500. Scans
reject changing totals, duplicate IDs and incomplete pages. Only complete generations
are published, by an atomic pointer change. Candidate JSON is compressed on disk.
Canonical random views reuse candidate data and apply a stable seed before paging.

The default limits are two index workers, eight active or queued builds, 128 cached queries,
32 per owner, two million candidates per query, a 120-second build deadline and a
1 GiB main-plus-journal budget. A request waits up to eight seconds for its query's first
generation (a search's kinds are prepared together, within the same time), then answers
HTTP 503 with `X-Shijhon-View-State: indexing` while the build goes on; apps do not ask
again, only the native website's helper does. An account's newer
search from the same app that needs preparing cancels the build of its previous one,
unless a request from another app waits for it too; one answered directly lets that build
finish for the requests waiting for it, since a burst's lookups can each be needed. A
search's build that no request waits for stops once its app has searched for something
else. Each upstream page has a 32 MiB body limit. The cache
uses a private directory (0700) and database (0600). Credentials are neither persisted in
this cache nor logged. A completed generation with unchanged identity, grants and
source generation remains readable during its bounded background refresh. Every user
request still revalidates current access. Cache capacity or source failures produce an
explicit error, never an incomplete success or an unfiltered answer.

## Native browser integration

Shijhon serves its own small same-origin transport helper and attaches it only to the
native app's HTML. Navidrome's binary, source, bundled JavaScript, CSP and authoritative
state remain unmodified. Other assets and routes pass through normally.

The helper retries only GET/HEAD music reads whose response is exactly HTTP 503 with
`X-Shijhon-View-State: indexing`. It preserves the original request, credentials,
headers and abort signal, including cancellation during retry timers. Retries honor a
bounded `Retry-After`, stop after 30 seconds or 32 attempts, and return the final error
normally. Writes, authentication, audio, dashboard/OAuth requests, cross-origin calls
and unrelated failures are never retried. Common native browsing queries prewarm after
a verified caller becomes available. A first native deep link can register that
caller's transient bearer and start a missing source index without a second account.

On a fresh installation or upgrade, Shijhon prepares the initial source index with its
service account as it starts; nobody needs to sign in. An existing complete source
survives restarts. Until the first one is complete, library lists answer HTTP 503 with
the indexing marker ("indexing, retry shortly"). Only when the service account cannot
prepare it - Navidrome refuses its sign-in, it is no admin, or it may not read the
configured library - does a library list answer HTTP 503 without the marker, with a
message that says which, and the Collection page says the same. Album and artist pages
answer from Navidrome meanwhile. Import provenance comes from Shijhon's own records,
never from the account that read the index or from REST file paths.

For a caller with several physical-library grants, collection policy applies only to
the configured Shijhon library. Other authorized music remains in combined totals and
pages. A private, complete caller-native structural scan supplies those other-library
relationships without changing the shared source index. Explicit other-library-only
queries pass through. `musicFolderId` counts only where Navidrome reads it - album
lists, shuffle, genre songs, favorites, artist indexes and searches - and as Navidrome
reads it, as a number ("01" is library 1; a value that is no number names none).
Streams, downloads and pages ignore it, as Navidrome does: a placeholder's stream with
another library's folder is still a placeholder's stream. REST combined browsing can reuse that private complete scan;
if it is missing and the caller's native bearer is not at hand (an app's request), it is
read with the service account: only the other libraries Navidrome grants that caller now,
each song checked to be in one of them. Those structural relations are shared by the
accounts that read the same libraries, each request intersecting them with its caller's
current grants. They are read again in the background after a new snapshot of the
configured library and once they are five minutes old, by one build for all those
accounts (after a failure not again for a minute, doubling up to ten); reads go on with
the last complete ones meanwhile, and lists keep their identity across snapshots. Their
source pages keep only the structural fields the relations use.

# The add-on protocol

Requests are relative to an add-on's base URL: its manifest URL without `/manifest.json`.
Where the protocol comes from, and its guides: [development.md](../development.md#the-add-on-protocol).

| Request | Used for |
|---|---|
| `GET /manifest.json` | `id`, `name`, `resources` (Shijhon uses `isrc`, `resolve`, `search`, `stream`, `availability`, `cached` and `catalog`), `settings` (their keys, defaults, types and options; a free-text setting is write-only on the dashboard unless it says `"secret": false`), `allowDownloads` ([below](#allowdownloads)) |
| `GET /resolve-isrc?isrc=…` | Finding a track by its ISRC: `{"trackId": "…"}` (or `"id"`); HTTP 404 when the add-on does not have it |
| `GET /resolve?title=…&artist=…&durationMs=…&isrc=…` | The fallback when the ISRC lookup finds nothing: the answer's `item` |
| `GET /search?q=<artist> <title>` | The fallback at an add-on without `resolve`: its `tracks` |
| `GET /stream/{id}` | The link to the audio: `{"url": "…"}`, optionally with `format`, `container`, `codec`, `quality`, `expiresAt` and `headers` |

Shijhon does not send the `quality` and `atmos` request parameters.

## Finding a song

An add-on needs `stream` and at least one way to find a song: `isrc`, `resolve` or
`search`. An add-on whose manifest lists no `stream` is used only for its catalog: plays,
availability checks, downloads and preparation never ask it for a song. Shijhon asks, in
this order:

1. `/resolve-isrc`, when the add-on declares `isrc` and the song has an ISRC.
2. If that is not asked or finds nothing: `/resolve`, when the add-on declares `resolve`.
3. At an add-on without `resolve`: `/search`, when it declares `search`. An add-on that
   declares `resolve` is never searched for a song.

A song that came from an add-on's catalog (the add-on that is the catalog, or one a
playlist import found it in) is asked of that add-on by its own track ID, without a
lookup.

**Matching.** An item of `/resolve`, or a track of `/search`, is the song only with the
same title, artist and version (not a live, remixed or clean one of an explicit track) and
a length within 3 s. One without a length counts only with the song's ISRC; one with the
song's ISRC is the same version, whatever its title says about clean or explicit. A title
or an artist of more than 500 characters is no match.

A search's `tracks` are read as the catalog's are: `id`, `title` (or `name`), `artist`
(a name), `duration` in seconds (or `durationMs`), `isrc`, `explicit` (or `isExplicit`) and
`album`. The first 100 are compared, and a search counts as one lookup at the add-on's
limits. Of several tracks that match:

1. The one with the song's ISRC.
2. The version Shijhon looks for: explicit, or clean when the song's title says "(Clean)"
   or the catalog marks it clean. It is told first by the track's `explicit` flag (true
   or false, 1 or 0, or "true", "explicit", "yes", "false", "clean", "no"), then by its
   `album` title ("(Clean)", "(Clean Version)", "(Edited)" or "(Edited Version)" for clean,
   "(Explicit)" for explicit). Each time: that version first, then a track without a
   marker, then the other version.
3. A track without another ISRC, then one whose own title names the version, then the
   closest length.

## Answers and errors

- The add-on's settings go along as query parameters on every request: the manifest's
  defaults, overridden by the installation's. A query in the add-on's link goes along too.
- Answers are read leniently (numeric IDs, empty optional fields). A JSON answer may be
  1 MiB at most.
- HTTP 404 means "not here", 401 and 403 are refusals (at `/resolve` and `/search`: the
  add-on does not have the song), 410 an expired link, 5xx errors.
- HTTP 503 with a valid `Retry-After` (seconds or an HTTP date; any body) means "not ready
  yet": the add-on is preparing the audio. At `/stream/{id}`, Shijhon asks again after
  that time (half a second at least), as often as the add-on's time for the song allows
  (in a play the app's wait, `max_wait_seconds`; for a download its time for a download,
  `budget_seconds`, else `[delivery] budget_seconds`). When the time named is longer than
  what is left, it stops asking. This is no error: it counts toward no cooldown, and a
  retry of the song asks that add-on again. An attempt that waited until its time ran
  out counts as a timeout; one whose first answer named more time than was left moves on
  at once and counts as none. Either way it is kept among the add-on's recent attempts
  as one without audio. At the add-on's other requests such an answer is not counted as
  an error either. A catalog request asks again after that time while its own time lasts
  when the add-on is busy: the answer's JSON `error` ends in `busy` (`{"error":
  "worker_busy"}`), or it names 5 seconds at most. A busy answer never makes radio or
  searches pause, and a longer "not ready yet" fails the catalog request at once. At the
  audio link's own address, a 503 is an error, with or without `Retry-After`. A 503
  without a valid `Retry-After` is an error, unless it says the add-on needs sign-in
  (next).
- HTTP 503 with a JSON object whose `error` is `"needs_sign_in"` means the add-on can't
  answer until its operator signs in again (or verifies an account). It may add `"url"`,
  an `http` or `https` address of the add-on's own page where they do. For example:
  `{"error": "needs_sign_in", "url": "https://addon.example/manage"}`. A user name or
  password in the address is left out, and an address that isn't `http` or `https` is
  not shown. Shijhon reads this answer from any request: a song's lookup, its link, its
  availability check, its audio (a DASH manifest and its segments too), the reads of the
  add-on's manifest and the catalog's requests, whether or not the answer has a
  `Retry-After`. It is no error, counts toward no cooldown and is no failed start of the
  add-on. Plays and downloads pass an add-on that streams over for 10 minutes at a time
  and ask it again after them; a playlist preparation waits for it as for a rate limit.
  An add-on with a catalog only is not passed over. When a play or a download reads the
  manifest of an add-on with a catalog only and that read itself answers that it needs
  sign-in, the add-on is passed over like any other, because Shijhon can't yet tell that
  it has a catalog only. The Add-ons page, the plan, Diagnostics and a play's steps show
  "Needs sign-in", with a link to that page, until the add-on delivers audio again (one
  with a catalog only: until its catalog answers again). Its operator tells Shijhon they
  signed in with **Check again** beside it on the Add-ons page; saving its settings does
  the same, and so does turning it off and on, though that also ends playlist
  preparations that wait for it alone. Album matching does not rest on such an answer
  from the catalog's add-on. Keep that body small (16 KiB at most); a longer one is read
  as a plain 503.
- HTTP 429 is a rate limit: nothing new is asked of that add-on until its `Retry-After`
  (seconds, a fraction accepted, or an HTTP date; an hour at most; 30 seconds when it
  names none). Other add-ons at its address are asked as before. A later 429 can only make
  that longer. When the audio request answers 429, audio requests
  stop too. The pause is kept in memory, so a restart asks again.
- The audio link is a file (progressive HTTP, ranges welcome), a DASH manifest or an HLS
  playlist. A DASH manifest is told by the answer's `"manifest": "dash"`, a path ending in
  `.mpd`, or `Content-Type: application/dash+xml`. An HLS playlist is told by
  `"manifest": "hls"`, a path ending in `.m3u8`, an HLS content type
  (`application/vnd.apple.mpegurl`, `application/x-mpegurl`, `audio/mpegurl`), or, when
  the content type is a generic one (none, `text/*`, `application/octet-stream`) and the
  answer is at most 1 MiB, by its first bytes, `#EXTM3U`.
- A strong `ETag` on a track's audio names that audio's bytes on every link. When a link
  is renewed, with another query or another path, the same strong ETag and size for the
  same track ID must mean the same file. The content-hash and version ETags of storage
  services and CDNs already behave this way. Shijhon uses the rule to let a play go on
  with a renewed link, and it reads the new link's first bytes as a check. An add-on that
  cannot keep the rule sends no ETag or a weak one.
- Every request carries `User-Agent: Shijhon/<version> (+https://github.com/Jasshl/shijhon)`;
  the request for the audio too, unless the link's `headers` set another. Those headers go
  only to the link's own host.

## DASH links

- **Played:** a static manifest with one period, and audio in MP4 (AAC, FLAC, ALAC or MP3),
  in any standard layout (`SegmentTemplate` with a `SegmentTimeline` or a duration,
  `SegmentList`, `SegmentBase`). Relative addresses resolve against the manifest's own
  address, after its redirects; segments may be on another host.
- **Not played** (the next add-on is asked): a live manifest, several periods, protected
  or encrypted audio, other codecs (Opus, Vorbis, AC-3) or containers (WebM), a manifest
  over 1 MiB, more than 3,000 segments, a song over 1 GiB. Audio shorter than the
  catalog's song by more than `length_tolerance_seconds` or `length_tolerance_percent` is
  not played either; the add-on is asked again after a minute.
- **At once**, the default: Shijhon first asks each segment for its first bytes, 4 KiB of
  the first eight and then about twice what those needed (about 60 requests for a
  four-minute song, 8 at once). They tell its size and its `moof` box. From them Shijhon
  writes the song's library file: a native FLAC with a seek table, an MP3 with an Info
  frame, or an M4A with its index first for AAC and ALAC, with the song's tags in it. The
  file is served from then on, each segment's audio written into it as the segment
  arrives, and with **Keep streamed songs** on exactly that file goes into the library. A
  seek waits only for the segments it needs. A segment must keep the size and the `moof`
  its first bytes told; after a new link, a play continues only with the same segments.
  An add-on may answer the first range of a segment with fewer bytes than were asked for,
  such as its boxes before the audio when the audio is not ready yet: that is all Shijhon
  needs of it before the first byte.
- **Segments that are byte ranges of one file:** Shijhon asks for the first bytes of all of
  them, and the init segment, in one request for several ranges, and the server should
  answer it with `multipart/byteranges`. A server that answers with the whole file or with
  one range gets the older form for its songs, remembered for an hour: one `audio/mp4` file
  of the init segment, an index and the segments, also for FLAC, which needs no request
  before the first byte. So does a stream whose segments each hold several movie
  fragments. The library then gets a FLAC, M4A or MP3 file copied out of it, which is
  another file than the one the app was sent. An add-on gets the library file served at
  once most simply by giving each segment an address of its own.
- **Joined first** (`dash_start = "complete"`, and always when the segments do not tell
  their size or the stream is a single file): the same library file, made of the segments
  once all have arrived (ffmpeg copies audio the native file is not written of), served
  once complete. A joined file and a file served at once of the same segments and tags
  have the same bytes.
- **ETags:** a file served at once is named by the add-on's track, its layout and every
  segment's size and strong ETag, so a strong ETag on a segment must name the same bytes
  on every link, as for a track's audio. A segment must come with the size and strong ETag
  it first had, also on a renewed link; otherwise the file is planned anew. Without strong
  ETags on its segments the file is named by its exact link too, as a direct link's file
  without one is: a play goes on on the same link only, and a renewed link or a restart
  begins it anew.
- **Requests:** each segment request and each request for a segment's first bytes is one
  of the add-on's audio requests, up to `dash_segments_at_once` (4) segments at once for
  one song. Every
  address, redirects included, is checked against the add-on's `reach`. A request that
  fails with HTTP 5xx or a broken connection is asked once more. An app's `HEAD` request,
  or its request for the first bytes, starts the whole song being fetched in the
  background, and a song not ready in time is fetched on up to `max_wait_seconds`.
- **Quality:** the highest within `dash_quality_from` and `dash_quality_to`; with none in
  the range, the next add-on plays. Lossless is above every bitrate; a bitrate within 5 %
  of an end counts as at it, because manifests state peak rates.

## HLS links

- **Played:** a playlist that ends (`#EXT-X-ENDLIST`), of segments in fragmented MP4 after
  an `#EXT-X-MAP`, in MPEG-TS (an `#EXT-X-MAP` of its tables too), or packed audio (ADTS
  AAC, MP3, AC-3 or E-AC-3, with or without their ID3 timestamps). Segments may be whole
  files or byte ranges of one (`#EXT-X-BYTERANGE`), and plain or encrypted with AES-128
  (`METHOD=AES-128`, each segment encrypted on its own with CBC and PKCS7 padding, the IV
  stated or the segment's media sequence number). An `#EXT-X-MAP` declared while an
  AES-128 key is in force is encrypted with that key and must state its IV. A key's
  address may be on another host, or a `data:` address. Addresses resolve against the
  playlist's whole address after its redirects, its query included.
- **Master playlists:** the variants that state audio codecs alone (no video codec, no
  `RESOLUTION`), the audio renditions (`#EXT-X-MEDIA:TYPE=AUDIO` with a `URI`), and the
  variants that state neither codecs nor a resolution. A rendition's codec counts as known
  when every variant that uses its group states its codecs and they name the same one
  audio codec; its bandwidth counts as known when it is its group's only rendition and an
  audio-only variant uses the group. Of the offers whose codec and rate are known, the
  highest within `dash_quality_from` and `dash_quality_to` plays, as for DASH: lossless
  (FLAC, ALAC) above every bitrate, the others by `AVERAGE-BANDWIDTH`, else `BANDWIDTH`.
  When none of those is in the range, a rendition whose rate is not stated plays (one of a
  known codec first, then the group's default), and then a variant that states no codecs,
  by its bandwidth. An offer whose codec is not stated must turn out lossless or not as
  the range asks, once its audio is read. Variants that state video are never fetched. A
  media playlist offers no choice and plays whatever its rate.
- **Not played** (the next add-on is asked): a live playlist (no `#EXT-X-ENDLIST`), a
  playlist in several parts (an `#EXT-X-DISCONTINUITY`, or a different `#EXT-X-MAP`,
  after its first segment), `SAMPLE-AES` or any `KEYFORMAT` other than `identity`
  (FairPlay and other DRM), in a media playlist or as a master playlist's
  `#EXT-X-SESSION-KEY`, a gap (`#EXT-X-GAP`), a delta playlist (`#EXT-X-SKIP`), variables
  (`#EXT-X-DEFINE`), an encrypted `#EXT-X-MAP` without its IV, a media sequence number
  outside 0 to 2^64-1, a playlist that does not follow the grammar (its first line not
  `#EXTM3U`, a segment without its `#EXTINF` duration, a malformed attribute list or
  duration, an attribute named twice, a key without its `METHOD`, a media sequence number
  after the segments, master and media tags in one playlist), a codec other than AAC, MP3,
  FLAC, ALAC, Opus, AC-3 or E-AC-3, a playlist over 1 MiB, more than 3,000 segments, 512
  keys or 256 variants and renditions, a song over 1 GiB, and audio shorter than the
  catalog's song as for DASH.
- **Joined first**, always: the segments are fetched, decrypted and written in order, and
  ffmpeg copies the audio without converting it into a FLAC, an MP3, a fast-start M4A
  (AAC, ALAC, AC-3, E-AC-3) or an Ogg Opus file. From there an HLS song is like a joined
  DASH song: ranges, final form, **Keep streamed songs**, conversions and the library
  copy. A catalog song played before its album is added is joined at once, while its tags
  are computed, and is served with them when they are there by the end of the join (or,
  for a quicker join, 0.25 seconds from its start for a play from the beginning, a second
  for a seek). When they are not, the link's file is served without them, to every later
  request of that play and link too, and the library copy gets its tags when it is kept. ffprobe, which comes with
  ffmpeg, tells the joined audio's codec; without it, an HLS link's first playlist is read
  but nothing more of it is asked for. `[delivery] dash = false` turns off DASH links
  only.
- **Requests:** the playlists, the keys and the segments are the add-on's audio requests,
  as DASH segments are: its client, its limits and `reach` for every address and
  redirect, `dash_segments_at_once` (4) segments at once, one more try after HTTP 5xx or a
  broken connection, the link's `headers` for its own host only. ffmpeg and ffprobe read
  only local files. A key must be exactly 16 bytes. For a link of a generic content type,
  an app's first `HEAD`, short range or seek reads the link's first bytes once (or takes
  them from the final form's read of them) to tell whether it is a playlist, asking again
  from where an origin that caps its ranges stopped.

## `allowDownloads`

With `"allowDownloads": 0` ([add-ons.md](../add-ons.md#allowdownloads)), songs prepared
for later (`prepare_when_not_ready`) also come from the other add-ons. When none has the
song, a `download` fails, a conversion plays in the add-on's own format, and share links
and the jukebox cannot play it. Readiness checks, and offline saves through ordinary
streams (they look like plays), still use the add-on. Shijhon reads a changed manifest for
this only at a restart or a change of the add-on list.

## The catalog endpoints

Asked of the add-on an installation chose as its catalog
([catalogs.md](../catalogs.md#the-catalog-of-an-add-on)), and by
[playlist imports](../playlist-imports.md#add-on-catalogs) of every enabled add-on that
declares a catalog. Its manifest must list the resources `search` and `catalog` and have
an `id`, which identifies its catalog.

| Request | Read from the answer |
|---|---|
| `GET /search?q=…` | `tracks`, `albums` and `artists`, each a list; anything else is ignored |
| `GET /album/{id}` | The album's fields and `tracks`, in the album's order |
| `GET /artist/{id}` | The artist's fields, `albums`, and `topTracks` (or `tracks`), the most popular first |

| Item | Needed | Optional |
|---|---|---|
| track | `id`, `title` (or `name`), `duration` in seconds (or `durationMs`) | `artist` and `album` (names), `isrc`, `artworkURL` (or `cover`) |
| album | `title` (or `name`); `id` in a list | `artist`, `year` or `releaseDate`, `trackCount` (or `totalTracks`), `artworkURL` (or `cover`) |
| artist | `name` (or `title`); `id` in a list | `artworkURL` (or `cover`) |

- An item without what is needed is left out. A list is read up to 100 items (500 tracks of
  an album, 500 albums of an artist), a title or name up to 500 characters.
- A track without a length is left out (a placeholder is a file of the song's length). Its
  album is then incomplete, as is one with fewer tracks than its `trackCount`: it never
  completes an album in the library.
- Track and disc numbers are not part of the protocol: tracks are numbered in the order of
  the answer, as one disc.
- An album or artist answer may leave its `id` out; one it has must be the ID asked for,
  or the answer is refused. An unknown ID is answered with HTTP 404.
- A track without an `isrc` is kept; other add-ons then find it by title, artist and
  length, which misses more often.
- `artworkURL` is fetched by Shijhon, from public addresses only, as a raster image of
  10 MiB at most. Apps are given the address only with the full-catalog extension
  and its artwork opt-in below.
- IDs are used exactly as sent. A song is asked for at `/stream/{id}` with the catalog's
  track ID; an ID that is refused is then looked up as any other song.
- Catalog requests count against the API request limit, behind the song being played
  (an import's behind every app request). None are sent while the add-on is passed over
  or paused after a 429, and a 429 on one of them pauses lookups too.
- When only some lists are needed, as for a radio's song lookups, a search names them in
  `kinds` (`track`, `album` and `artist`, comma-separated), and the add-on may search those
  alone. Lists not asked for are ignored, and an add-on that answers HTTP 400 to `kinds` is
  searched without it until Shijhon restarts.
- An import searches for `<artist> <title>` and opens the album of the track it matches;
  a track that names its album by title only has that album found by a search for the
  album's title and artist.

## Recommendations

A catalog add-on can list either or both resources in its manifest. Each
request uses the add-on's own ID. Return up to `limit` items in order of
similarity, best first, in the same format as a search. Return an empty list
when there are no matches. Neither resource requires `fullcatalog`.

| Resource | Request | Answer |
|---|---|---|
| `similarartists` | `GET /catalog/artist/{id}/similar?limit=20` | `{"artists": […]}` |
| `similartracks` | `GET /catalog/track/{id}/similar?limit=20` | `{"tracks": […]}` |

## The full-catalog extension

Shijhon's own, optional. An add-on listing `search`, `catalog` and `fullcatalog` in
its manifest's `resources` can supply the catalog interface's richer metadata and
lookups. Add-ons without `fullcatalog` keep the behavior above. Other clients can
ignore the additional fields and paths.

The optional manifest object `fullCatalog` declares an identity and artwork permission:

```json
"fullCatalog": {"key": "examplemusic", "region": "us", "clientArtwork": true}
```

- `key`: optional, lower-case letters and digits starting with a letter, at most 32
  characters. `addon` prefixes, `demo` and `none` are reserved. A key claims that the
  add-on's item IDs have the same meaning as every other source of that catalog key.
- `region`: optional, empty by default; lower-case letters and digits, at most 16
  characters. Saved matches and catalog lists belong to the key and region together.
- `clientArtwork`: optional boolean, false by default. Allows apps to receive image
  addresses, checked only for items actually shown: only HTTPS on public hosts, with
  no credentials in the authority. Host resolution is bounded; an unresolved, slow or
  private host leaves the field out. Checks share one DNS lookup per host and port;
  verdicts are cached for five minutes (30 seconds for unresolved or slow hosts).
  Cover IDs remain available through Shijhon's ordinary image checks and limits.

Only the configured catalog can use a declared identity, confirmed in `[catalog]`
`identity` as `key.region` (or `key` without a region). The Catalog page shows the
chosen add-on's claim beside the saved identity; selecting **Confirm this identity**
and saving confirms it. An unrelated save preserves the saved identity. Without
confirmation, the catalog keeps the add-on's key and tagged IDs, while still reading
the extension.
Confirming later changes the catalog key and starts saved matches and catalog lists
over. Before catalog requests, including cached answers, a confirmed catalog rechecks
its manifest if the last check was at least five minutes ago. An answer naming a
different item forces a recheck too. Concurrent checks share one request at background
urgency, bounded by two seconds or the catalog timeout, whichever is shorter. Failure
keeps the known manifest; age-based retries wait five minutes. A confirmed identity
that no longer matches a successfully read manifest stops catalog requests
with an `invalid` error asking for confirmation on the Catalog page. Nothing is
silently re-keyed; declaration changes between checks cannot be detected immediately.
Saved discographies, top songs and radio lists remain usable after restart while the
manifest cannot be read: an unchecked identity is not a confirmed change.
With confirmation, item IDs are used unchanged: letters, digits and dots, at most 190
characters; `.` and `..` are not path segments. Invalid IDs are left
out. Playlist imports' other add-on catalogs always keep their add-ons' keys; the
configured add-on is skipped by its key. For audio, only that configured add-on receives
an unchanged catalog item ID directly, and only while its current declaration matches
the confirmed identity and the song's catalog key. Other add-ons, unconfirmed claims
and changed declarations use ordinary recording lookup and matching. Catalog references
under an add-on's key retain their existing direct-ID behavior.

### Fields

All additional fields are optional. The existing required ID, title and positive
track duration still apply, as do the existing alternate names.

| Item | Additional fields |
|---|---|
| Track | `discNumber`, `trackNumber` (integers >= 1); `explicit`, `clean` (booleans); `artists` (`[{"id":"…","name":"…"}]`, either ID or name may be omitted); `album` (`{"id":"…","title":"…"}` or a title string); `releaseDate`; `genres` (strings); `artworkTemplate` |
| Album | `artists`; `kind` (`album`, `single`, `ep`, `compilation`, otherwise the title rule above); `explicit`, `clean`; `label`, `upc`, `genres`; `artworkTemplate`; `incomplete` (boolean, on album answers); `license`, `licenseUrl`, `sourceUrl` |
| Artist | `artworkTemplate` |

A declared `single`, `ep` or `compilation` kind takes precedence over the title.
For `album`, a title ending in "- Single" or "- EP" supplies the more specific kind;
otherwise it remains an album. Missing or unrecognized kinds use the same title rule.
The resulting kind is reported in OpenSubsonic `releaseTypes` on artist releases and
album answers.

Track fields apply to search results, album tracks, top tracks and the new lookups;
album fields apply to search results, album answers and every release page. Dates are
`YYYY`, `YYYY-MM` or `YYYY-MM-DD`; album `year` remains an alternative. ISRCs are
normalized to 12 upper-case letters and digits. `durationMs` preserves milliseconds;
`duration` remains seconds. `explicit` takes precedence if both version flags are true.
Artist IDs are used when supplied; missing artist items can be found by name.
An `artists` entry with only an ID retains that reference without fetching its name.
The `artist` display credit stays unchanged; individual artist names are kept only
when supplied. Entries with neither a usable ID nor a name are ignored. Artist search
results and artist-page objects still require a name.

When every album track has both numbers, its own disc and track numbers are used.
Otherwise all tracks are numbered in answer order on disc 1, with `numbered` false.
Missing or skipped tracks, or fewer tracks than `trackCount`, mark the album incomplete.
On full-catalog album answers, an explicit `incomplete: true` or `incomplete: false`
replaces only the advertised-count comparison without changing `trackCount`.
An empty track list or any listed track Shijhon could not read still marks the album
incomplete, even with `incomplete: false`.
This lets a catalog distinguish unread tracks from source tracks unavailable in its
market. The add-on must set it true when its own bounds or parsing omit tracks that
make the result incomplete. Absent or non-boolean values keep the count/list rule;
add-ons without `fullcatalog` ignore this field.
For music under an open license, an album may name its `license` (a short name such as
"CC BY 4.0", at most 80 characters), the license's address (`licenseUrl`) and the
release's own page at its source (`sourceUrl`). Both addresses are HTTP(S) addresses that
Shijhon shows as links and never fetches. An album with a `license` is listed on the
dashboard's **Licenses and credits** page while it is in the library, and the files
Shijhon writes for its songs carry the credit in their tags: `COPYRIGHT` ("<year>
<artist>. Licensed to the public under <license> verify at <sourceUrl>"), `LICENSE` and
`COMMENT` as Vorbis comments, and TCOP, TXXX:LICENSE with WCOP, and COMM in ID3, or
`cprt`, the iTunes `LICENSE` atom and `©cmt` in MP4 for audio that takes a file's place.
Shijhon's own answers to apps carry no license fields. The fields say
nothing about which recordings the album holds, so a change in them is no change of the
release.

An `artworkTemplate` is an HTTP(S) address with `{w}` and `{h}` for dimensions;
otherwise `artworkURL` is used. Templates remain usable by cover ID after size
substitution and a restart.

### Requests

| Request | Answer |
|---|---|
| `GET /search?q=…&limit=N` | The existing search object; `limit` is 1–100 per item type |
| `GET /catalog/track/{id}` | One track object, with its `album` object |
| `GET /catalog/isrc/{isrc}` | `{"tracks": […]}`, each with its album object; an empty list or HTTP 404 when none |
| `GET /artist/{id}` | The existing artist object, with optional `releasesNext` cursor |
| `GET /catalog/artist/{id}/releases?cursor=…` | `{"albums": […], "next": "cursor"}`; null or absent `next` ends the list |

Single-song and ISRC requests provide album references without a search for the album.
Confirmed catalogs can look a song up immediately after restart. A catalog under the
add-on's key uses these requests once its manifest has been read; until then, the
legacy no-request song lookup is preserved.

Cursors are opaque strings of at most 512 characters, returned unchanged in
the URL-encoded query. Shijhon reads at most 50 pages including the artist answer,
and 5,000 releases, keeping the first occurrence of each album ID. An invalid cursor
ends the release list, treated as its end just like the paging bounds. Invalid or
repeated cursors and bounds log a short notice without cursor text.
One artist's pages share the catalog timeout, including the first page and pacing:
this keeps a large discography from multiplying the request's wait by its page count.
A deadline or later page failure returns the releases already read and logs a notice;
that partial list is cached in memory for at most 60 seconds and is never saved as a
complete discography. Successfully fetched pages stay cached for the ordinary catalog
cache duration, so a retry resumes without fetching them again. Every page takes an
add-on API turn.
Each full-catalog list is limited to 100 items, except the first artist page's releases
(500) and album track lists (500); answers remain at most 1 MiB and text fields 500
characters.

Every request uses the add-on's settings, network policy and API request limit,
behind the song being played. HTTP 404 is not found, 401/403 unauthorized, 429 pauses
requests using `Retry-After`, and 5xx is unavailable (a 503 with `Retry-After` too, but
it is not counted as an add-on error, and a busy one is asked again as described above).
Failures contain no addresses or credentials.

## The availability extension

Shijhon's own, optional. An add-on that lists the resource `availability` answers
`GET /availability?isrc=…&title=…&artist=…&durationMs=…` with
`{"available": true | false | null, "id": "<its track ID>", "preparing": false}`: whether
it can deliver this recording now (`null`: it cannot tell). The
check must be quick and change nothing. Shijhon asks only with `[delivery] ready_checks`
on, for a song someone plays. With `prepare_when_not_ready` also on, when no add-on has
the song ready, it adds `prepare=true` to ask one that said no to prepare the recording
for next time.

This extension reports ordinary readiness. It does not bind a cached quality or forbid
preparation when `/stream/{id}` is later requested. A ready ID can be looked up again if
it expires; it is not used as a cached-delivery guarantee.

## The cached delivery extension

Optional and separate from ordinary readiness. Standard add-ons need not implement it:
download scheduling works with their normal lookup and stream endpoints.

An add-on declaring resource `cached` answers
`GET /cached?isrc=…&title=…&artist=…&durationMs=…` with
`{"available": true | false | null, "selector": "<opaque cached-variant selector>"}`.
An optional `version=clean|explicit` supplies the catalog's version flag when known.
The check must be quick and have no side effects: it must not start a download or
preparation. `true` means a complete cached variant of the correct recording is
retrievable now; `false` means none is available; `null` means the add-on cannot tell.
Any cached quality is acceptable. The selector binds the actual variant, rather than
an ordinary recording ID or a requested quality.
Shijhon omits `quality` and `atmos` settings on these two cached endpoints so preferred
settings cannot replace that selection.

Shijhon asks `GET /cached-stream/{selector}` for its usual stream descriptor (`url`,
optional format, codec, expiry and headers). This request and the resulting audio link
must serve that cached variant or fail, without preparing audio or choosing a different
uncached quality. A missing or expired selector returns HTTP 404 or 410. Shijhon never
replaces it through ordinary lookup within the cached path. It can check again or return
to the separately limited ordinary acquisition path.

The add-on handles backend cache calls and credentials. Shijhon uses only these generic
endpoints and still applies download permission, network policy, recording and audio
checks. A positive answer without a selector is unknown. The selector is treated as an
opaque path segment and is not shown in logs or on the dashboard.
Selectors must be nonempty, at most 512 characters, and neither `.` nor `..`.

## The plan in detail

The rules behind [the plan](../add-ons.md#the-plan) on the dashboard's Add-ons page.

An add-on still trying when another's audio comes counts a timeout toward its cooldown
only when it was slow for itself: past its step's time and past `[delivery] slow_after`
times (2) its usual time to first audio. An add-on that has no usual time yet counts once
it is past its step's time. The last step has no time of its own: there the default step
time (`[delivery] budget_seconds`) counts as its time, from when it joined. Waits at the
add-on's own request limits are not its slowness. Give one that is often a little late but
works a higher **Slow after** of its own in its settings. When apps stop waiting with no
audio at all, every add-on still trying counts a timeout.

An add-on that times out `cooldown_timeouts` times in a row (2), slow or still trying when
apps stop waiting, is passed over for `cooldown_seconds`, and one that said it doesn't
have a song is not asked for it again for `miss_hours` (24).

A play's audio is held while it goes on: Shijhon reads the add-on's answer on to the
song's end while the app stays connected - also a song the app only loaded ahead - and
feeds the app from it. The play's seeks, and an app reading on after a pause, are served
from it at once, without asking the add-on again, also once the song's link expired and
the add-on gives no new one. Only the play's own file is used: the same add-on track, size
and ETag (without an ETag, the same link or the same first bytes); what is not held yet goes
to the add-on as before, and a new link to a file the add-on gives no ETag for is accepted
only when its first bytes are the play's. An add-on that asks not to be used for downloads
(`allowDownloads`) is read only as the app reads. With **Keep streamed songs** on, a song
held in full goes into your library; a play's start and its seeks count together when they
are of the same file at the add-on.

Navidrome serves a song as one file whose bytes, offsets and size never change, and apps
are built for that: they ask for the rest of a file and join the answers. So for the
common formats Shijhon sends a placeholder's audio as the file that will be in the library.
For a direct link to MP3, native FLAC, M4A, Ogg Opus or Ogg Vorbis, the song's tags are
written in while the audio passes, in place of the file's own tags and pictures, followed
by 4 KiB of reserved tag space. The answer's size, ranges and ETag are that file's from the
first answer on, also for a `HEAD` request, and an app's range is mapped to the ranges of
the add-on's file it is made of. The same file at the add-on and the same tags always give
the same bytes, so a restart of Shijhon changes nothing for an app that holds part of a
song. A link has one such file for all its requests, with the tags the song had when the
link was first asked for. With **Keep streamed songs** on, exactly those bytes go into the
library. Tags that changed since are written into the reserved space, which leaves the
file's size and every audio offset as they were.

A catalog song played before its album is in the library is sent the same way, with the
tags its placeholder will have. Shijhon computes them when the play begins, from the same
catalog data the commit uses, while it looks for the song's link, and waits for them at
most a quarter of a second once the add-on's first answer is there. When they are not
ready by then, or the catalog cannot give the song's album, the add-on's file is sent as
it is, as before. When the commit then writes other tags, the play goes on with the file
it began with, and the commit's tags go into the reserved space when the song is kept.

Shijhon reads only a file's first part to do this: 10 bytes of an MP3 and its first frame,
a FLAC file's metadata blocks without its pictures, an M4A's `moov` box without the `meta`
box inside its `udta` box, or an Ogg file's header pages, which are written again on as
many pages as before. With each of these it reads the first 4 KiB of the audio, from the
audio's first byte: an MP3's first frame, and an M4A's first chunk as its index gives it,
whatever lies between the index and the audio. The `meta` box holds the file's own tags
and its cover. Shijhon passes over it by its stated size and writes the song's tags into a
new one, so a cover in an M4A costs a seek no more than one in an MP3 or a FLAC file.
Everything else in the `udta` box, such as a chapter list, stays as it is.

An M4A whose `moov` comes after the audio has a size a few kilobytes larger than the
add-on's file, which Shijhon states before it has read the `moov`. A request whose bytes
all lie before the `moov` is answered at once. A request that includes bytes of it, which
a request for the whole file does, first reads the `moov` with a request of its own and
writes the tags in, so the file is settled before the answer begins. A song that Shijhon
warmed ahead has had its `moov` read by then. When a `moov` cannot be rewritten, the file
is the add-on's own with padding up to the stated size, the same for every request, and
the song is tagged when it is kept. An MP3 that ends with an ID3v1 tag gets one with the
song's own values in those 128 bytes. A file whose size the add-on does not tell is sent
in final form too, without a size and without an ETag, except an M4A whose `moov` comes
last.

A request that starts in the middle of a song Shijhon has not seen yet sends the add-on two
requests at the same moment: one for the file's first part, and one for the audio from a
few kilobytes before the place the app asked for, which is as far back as the tags Shijhon
adds can move it. The app waits for one answer, as it would without the tags. The second
request is made only when one of the add-on's audio openings is free at once, and it gives
its opening back as soon as a request the plan needs would wait for one. When the file has
a tag or a cover of its own, Shijhon asks for the audio again from that much further on as
soon as the first part tells its size. Where more than 64 KiB lie between an answer and the
place needed, Shijhon reads on and asks for that place at the same time, and uses the
answer that has the byte first. When the file's first part already holds the range the app
asked for, the second answer is not waited for, and in any case it gets about a second
from when it was asked for. A song Shijhon warmed ahead is planned already, so a first
seek into it costs one request.

Every request after a file's first one carries `If-Match` with the strong ETag the add-on
sent, and an answer that names another file, another size or a content encoding is not
joined to it. The second request of a first seek is used only when the first part's answer
carries a strong ETag and the second one carries the same. An add-on whose audio comes
without a strong ETag gets no second request: its seeks take one answer after the other.
When the first part comes without an ETag and a later range comes with one, Shijhon begins
the request again by that ETag, and when the first part still names no file, it answers
from one whole answer of the add-on's, read from the start.

Some servers answer a range with fewer bytes than were asked for and say so. An app still
gets the whole range it asked for: Shijhon asks the add-on for the missing bytes, piece
after piece, with `If-Match` and the file's strong ETag, and joins the pieces. For a file
without an ETag it asks the same link, which has to report the same size. The first part
that a plan needs is read the same way. When a later piece fails or names another file,
the answer ends early, as it would when the add-on's connection drops. A partial answer
whose `Content-Range` and `Content-Length` disagree is never made part of a file in final
form, and never passed on for a song Shijhon has not decided yet: the request is made once
more when an add-on opening is free, and otherwise it fails before its answer begins. A
song already served as the add-on sends it passes such an answer on. An add-on that honors
`Range` and `If-Match` and sends a strong ETag with all its audio answers gets the fewest
requests and the fastest seeks.

A link that answers a request for a song in final form as expired, with HTTP 403 or 410,
is replaced by a new link from the add-on for the same track, and the request is made
again on it with `If-Match` and the file's strong ETag. This holds before the answer
begins and after it, for the file's first part, for each missing piece and for the rest of
the body, so a link that gives only a few answers still serves a whole range. One request
gets at most 16 new links. When no new link can be had, a later range of the song gets
HTTP 503 before its answer begins. A file without a strong ETag is not continued on a new
link within a request, because nothing would show the new link's answer to be of the same
file; its next request reads the new link's first bytes, as for any renewal.

The ETag of an answer in final form is Shijhon's own and starts with `sf-`. It is made
from what Shijhon wrote, the output's size, and the file at the add-on: the add-on, its
track ID there, the file's size, its strong ETag, and a digest of the file's first part as
Shijhon read it. The link's address is no part of it. A renewed link, with another query
or another path, therefore keeps the ETag, and so does a restart of Shijhon. Two add-ons
that happen to use the same ETag never share one of Shijhon's.

This rests on the rule above: for one track, a strong ETag names the same bytes on every
link. Shijhon checks it on every new link. It reads the file's first part again, with the
first 4 KiB of its audio, at the same moment as it asks for the audio, so a play that goes
on with a renewed link waits for one answer as before. A link whose first part differs
gives another file. That file gets another ETag, a request with `If-Range` gets the whole
new file, and a later range without a condition does not continue. A difference further
into a file with the same track, size, strong ETag and first part is not found. An add-on
that replaces audio under the same strong ETag is outside what Shijhon can promise, as a
file replaced on disk under a running play is for Navidrome.

An add-on that sends no strong ETag gets none from Shijhon either, because nothing else
tells that two of its answers are of the same bytes. For such a file, two answers of the
same exact link that report the same size count as one file. Another link continues a
play only when the size and the first bytes are the same. A play of a song in final form
continues only with the same track at the same add-on. A FLAC file whose plan chose one
byte more padding, so that the file does not have the silent placeholder's size, keeps
that padding for the play on every new link, and a new play decides its own. A DASH song
is written as its library file with the tags in it before its size and ETag are told,
whether it is served at once or joined first.

A request's conditions are answered the same way for every answer, in the order HTTP gives
them and before the range is looked at: `If-Match` first, then `If-None-Match` (304 when
the app has that file, 412 for a request that is not a GET or HEAD), then `If-Range`, then
the range. An `If-Range` that names another file gets the whole file with 200, never a
refusal. A range that cannot be met gets 416 only when the conditions let the request get
that far. A request for several ranges at once gets the whole file too.

Once a song is kept exactly as it was streamed, it is a library song like any other, and
Navidrome answers every request for it, whatever is done to the library's file later. That
includes a request that still names the ETag Shijhon gave, alone or among others, as a
strong or a weak tag, also after a restart of Shijhon: Navidrome's files have no ETag, so
an `If-Range` gets the
whole library file, which holds the same bytes unless its tags were changed since. Shijhon
asks no add-on for such a song and makes no file again.

Everything else is sent as the add-on sends it and tagged when it is kept, as before: raw
ADTS AAC, Matroska, Ogg FLAC, a fragmented MP4, WAVE, AIFF, DSF, WavPack, Monkey's Audio,
Musepack, WMA and Speex, a DASH song served as one MP4 file of its segments, and every
download and conversion fetched whole first.
The library's copy of such a song is another file (tagged, with other offsets), so a play
that began at the add-on stays on the add-on's file to its end, and only a new play gets
the library's. The same holds for a song in final form when another file went into the
library, for example a download's copy. While Shijhon holds the play's file, a range from
byte zero that the same app asks for continues the play too, because a web player may ask
for a song's start again and join it to the rest of the file it kept. For an add-on that
answers with DASH, that file is the one Shijhon made of the segments. A request without a
range is always a new play and gets the library's file. For songs sent as the add-on sends
them, Shijhon passes the add-on's strong ETag on with its answers. An app that asks for a
later range of such a song with the ETag it was given (as a browser's cache does) gets
that file whatever Shijhon remembers of the app's plays: from the audio it holds, the
song's link, or a new link whose answer has that tag. A start that names a file Shijhon
holds is answered from it, with 304 when the app says it has it. A file that Shijhon
holds whole and that a request names by its ETag is chosen by that name for a `GET` and a
`HEAD`, whatever range is asked for: the conditions are answered for that file, and then
the range against that file's size, so a range past its end gets 304 or that file's own
416 and never bytes of the library's copy. A `HEAD` begins no play. When the file cannot
be had, the library's copy answers as a last resort. An add-on that sends a strong ETag with
its audio makes this possible after a restart of Shijhon too.

Requests that nobody waits on never race. An app's fetch ahead goes to the plan's first
add-on alone, and warm-ahead and downloads ask one add-on at a time in the plan's order, so
several add-ons are not asked for the same song. Each add-on then has its **Time for a
download** (`budget_seconds`, else `[delivery] budget_seconds`), not its step's time. An
app's probe of a song just before it plays races like the play. When an app loads two songs
at the same moment, as a player with two audio elements loads the song it plays and the
next one, Shijhon cannot tell which one plays until the app reports it, so both race like
plays.

In Shijhon's log, each request's line gives its whole time - for a song, as long as the
app kept reading - and when Shijhon sent the answer's start and its first body bytes
(`start sent`, `first body sent`), and when it saw the app disconnect (`disconnect seen`).
"Sent" means handed to the web server: an app that already closed the connection does not
get it, and Shijhon notices a disconnect only when it looks, so an app can be gone before
the line says so. A request for a part of a file ends with the range it asked for
(`asked bytes=…`), followed by the conditions it named the file with, for example
`(if-none-match)`.

## Limits

| Limit | Default | Setting in `[delivery]` |
|---|---|---|
| API requests to one add-on | 5 a second, after 10 at once following a quiet moment | `addon_requests_per_second`, `addon_request_burst` |
| Audio requests being opened at one add-on at once, besides the songs being played | 4 | `addon_audio_openings` |
| Songs one user looks up at once | 4 | `user_routings` |
| Scheduled whole-song fetches for everyone at once | 4 | `bulk_downloads` |
| Whole-song fetches of one add-on or shared group at once | 2 | `addon_downloads` |
| New preparations of one add-on or shared group at once | 1 | `addon_preparations` |
| Whole-song downloads of one user at once | 4 | `user_downloads` |
| Optional hourly download quota | Off (0); burst 4 when a quota is set | `user_downloads_per_hour`, `user_download_burst` |
| Warm-ahead jobs at once, for all listeners | 2 | `warm_ahead_jobs` |
| DASH songs fetched or joined at once, for all listeners, besides the songs being played | 3 | `dash_joins_at_once` |

- An add-on's own limits (`requests_per_second`, `request_burst`, `audio_openings`): 0
  requests a second, or 0 openings, is no limit; the burst is 1 or more.
- Transfer and preparation limits are installation settings, not limits discovered in a
  standard manifest. Add-on overrides `downloads` and `preparations` inherit when omitted;
  0 removes that cap. Slots cover the full transfer, including a DASH background fetch.
- One add-on is its origin (scheme, host and port) and the `id` in its manifest. Add-ons
  served at one origin count separately: each has its own requests a second, audio
  openings, rate-limit pause and transfer capacity. One add-on configured twice shares
  them, with the stricter of its entries' settings. A manifest request made before the
  add-on's `id` is known (the first read of its manifest since Shijhon started, a
  dashboard check of a new address) waits its turn at the origin as a whole, under the
  strictest settings of the add-ons there, and once the `id` is known counts at the add-on
  too. Redirect hops to another origin count at that origin as a whole. An add-on whose manifest names no `id`
  counts at its origin as a whole.
- Add-ons with the same nonempty `capacity_group` share transfer capacity; connected
  groups use the strictest nonzero limit. Different origins do not prove independent
  accounts or workers. API pacing and rate-limit pauses stay per add-on and do not follow
  an account group.
- A source without the cached extension is unknown, not rejected. The scheduler chooses
  one source before its normal stream request, so it does not start preparation at every
  source while checking availability. Failures can move to another source in turn.
- Limits are per origin as the address is written: `localhost` and `127.0.0.1` count as
  two.
- A redirect of an API request counts as a request. A redirected audio request is one
  opening, however many redirects it follows; an opening lasts until the answer's first
  bytes.
- A request past a limit waits its turn within its own time; if no turn comes in time, it
  ends, and nothing retries it. Playlist preparation is the exception: its songs wait for
  a transfer slot, and for add-ons paused by a rate limit or a cooldown (an hour in all
  at most), and then ask again. The download timeout covers each transfer from its slot.

**A play or a download.** The song being played has turns of its own and never waits
for the limits per user; it takes from the hour's downloads without waiting, down to one
hour's worth below zero. Shijhon takes a request for the song being played when the app
reports that song as playing, or when it is a stream from the song's start and the same
app started fetching no other song in the half second before (`ahead_window_seconds`; 0:
every such stream waits its turn) - or only one, asked for together with it, as a player
with two audio elements loads the song it plays and the next one at the same moment: then
both are taken as the song being played, unless that app's own report names the other. So the limits per user slow down pre-loading, saving
many songs at once, probes (`HEAD`) and `download` requests for songs not reported as
playing, but not saves that come one by one as streams: those look like plays.

## Downloads and playlist preparation

The rules behind [downloads and playlist
preparation](../add-ons.md#downloads-and-playlist-preparation). Neither an app's
`download` request nor the Downloads page's playlist preparation needs a playlist batch
detector or a special add-on.

Playlist preparation also works with slow add-ons. Its songs wait for a free slot, and
the download timeout (`download_timeout_seconds`, 180 seconds) counts only from the
moment a song gets its slot. When every add-on that could provide a song is paused
(rate limited with HTTP 429 and `Retry-After`, cooling down after errors, or needing its
operator to sign in again), the song waits for the pause to end instead of failing.
Nothing is sent to a paused add-on until then; a 429 pauses only that add-on, not the
others in its shared group, which still share its transfer slots. A song fails when no
enabled add-on permits downloads or has it, or after waiting an hour in all for paused
add-ons. A waiting song holds none of the user's download turns. When it gets a slot while
the user's turns are busy, or while an app is fetching the same song, it gives the slot
back and tries again shortly, so app requests go first. If an app puts the song in place
meanwhile, the song counts as ready. A song your app reports as playing goes ahead of
other waiting work. Cancel also stops waiting songs. An app's `download` request does not
wait like this: it fails at once when its add-ons are paused, and its timeout includes its
wait for a slot.

The preparation limit bounds the requests Shijhon starts. An add-on can keep a remote
job running after a request ends; the standard protocol cannot cancel or confirm that
job. When readiness remains uncertain, Shijhon briefly pauses new preparation on that
backend rather than assuming the remote work stopped.

The optional [cached delivery check](#the-cached-delivery-extension) can select the exact
cached variant of the correct recording, at any audio quality. Shijhon keeps that choice
and uses local conversion when needed. A general readiness answer or quality label does
not prove that a file is cached.

An offline save sent as an ordinary stream still uses playback rules because that
request does not reveal offline intent.

## What a song costs an add-on

- A play of a song found by its ISRC and not looked up before: two API requests (the lookup
  and the link; three when the ISRC lookup finds nothing and the add-on has `/resolve` or a
  search) and one request for the audio, more when the listener seeks or the app asks in
  ranges.
- With `ready_checks`, an add-on with the availability extension that is not in the
  plan's first step gets one check for every song played. A check that names the track
  saves the lookup.
- An add-on in a step with others is asked for every song that reaches that step, also
  when another one's audio comes first; its request is then stopped.
- While a song plays, the next two are routed the same way (warm-ahead: the same requests,
  and the first bytes of the audio).
- An add-on that fails or lacks a song gets the requests up to that point.
- The manifest is read once after a start or a change of the add-on list, and when someone
  looks at the dashboard's Add-ons or Diagnostics page (at most once a minute).
  Catalog's **Check now** also reads it again. A confirmed full-catalog add-on additionally
  rechecks before catalog requests when its last check is five minutes old, and after
  an answer naming a different item, as described above. There is no manifest polling timer.
- Nothing is asked when albums are listed, searched or browsed, at startup or on a timer -
  except of the add-on that is the catalog: a search, an album and an artist page cost
  one request each before any full-catalog release paging (kept for `cache_seconds`),
  an artist opened from a song or an album two
  the first time, and the background check asks at its own pace. Playlist imports ask the
  catalogs of add-ons only for entries they match.

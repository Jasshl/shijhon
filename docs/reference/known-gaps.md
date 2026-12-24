# Known gaps

## Playback and add-ons

- A conversion streamed as the add-on's audio arrives is sent without a length, as Navidrome sends a fresh conversion. An app that asks for such a song again until it gets a length (NaviBeat does) is answered by a new conversion each time while `keep_streamed_audio` is off; the song plays meanwhile. With keeping on, the song is in the library after its first full answer, and Navidrome answers the repeats from its own transcoding cache, byte for byte the conversion the play began with. An app that then asks past the end gets Navidrome's own 416 answer, which NaviBeat 1.5 reads as audio and asks again a few hundred times within seconds before it stops, as it would against Navidrome alone.
- A later range of a play, fetched again from an add-on's unchanged link, is checked
  against the play's file by its strong entity tag. When the add-on's file has none (or
  only a weak one), a replacement of the same size at the same link is not told apart and
  can continue the play.
- An add-on's answer that tells its end only by closing its connection (no length and no
  chunked framing over HTTP/1.1) cannot be told from one that broke off, by Shijhon or by
  any other HTTP client: its app gets what came and a normal end either way. Shijhon does
  not hold or keep such an answer. Every other answer that breaks off reaches the app as a
  broken connection, as Navidrome's own server does when a file read fails.
- The Add-ons and Diagnostics pages check each add-on at most once a minute; the first load
  after that waits for the answers, several seconds while an add-on is slow or failing.
- A song saved to the library while it plays (downloaded, or kept from its stream) keeps
  the add-on's file for the play's seeks only while Shijhon keeps the song's link
  (`pin_ttl_seconds`, or less when the link expires sooner); a seek after that reads the
  library's file and can fail.
- A saved song Navidrome read as 0:00 (fragmented MP4 or Ogg FLAC audio saved before) is
  put in one piece in the background at least two hours after its last use - also when
  saved audio never expires. A play of it paused longer than that may fail to seek or go
  on afterwards, since the new file's bytes lie elsewhere; playing it again works (an
  answer being sent keeps reading the old file).
- A streamed song is sent as its library file only from a direct link in MP3, native
  FLAC, M4A, Ogg Opus or Ogg Vorbis, and from a DASH link with FLAC, MP3, AAC or ALAC
  audio, served at once or joined first. Other formats, a file whose first part is larger
  than 4 MiB or has a layout Shijhon does not write tags into, an M4A whose `moov` comes
  last when the add-on does not tell its size, a DASH song whose segments each hold
  several movie fragments, and one whose segments are byte ranges of one file on a server
  that answers no request for several ranges (remembered for its server for an hour) are
  sent as the add-on sends them, a DASH song as one MP4 file of its segments, and tagged
  when they are kept, so their library copy is another file.
- A DASH song served at once whose segments have no strong ETag is one file by its exact
  link, as a direct link's file without one is: a play goes on with it only on that link,
  so after its link is renewed, or after a restart with a new link, its later ranges are
  answered as for another file (the whole new file for `If-Range`, an error for a bare
  range). Another file behind the same link with segments of the same sizes is not
  noticed. An M4A whose edit ends early keeps the edit, which players follow; a reader that
  goes by the track's own length alone reads the whole audio's.
- A DASH song served at once asks for the first bytes of every segment before its first
  byte, as it asked for one byte of each before. Over a slow connection to the add-on
  that is more data: about 0.05 to 0.25 s more in the prototype's model at 2 Mbit/s and
  512 kbit/s. Segments that are byte ranges of one file used to need no request first;
  now they need one request for all of them (about 0.04 s with the add-on of the tests).
- A player that seeks in a FLAC file by searching it (FFmpeg's default without fast
  seeking), or reads an MP3 file from its start to find a place, waits for more segments
  for a seek into audio that has not arrived yet than it did with the MP4 file and its
  index. Chromium uses the FLAC file's seek table and the MP3 file's Info frame and waits
  for one segment, as before.
  An Ogg file's header keeps its page count, and a page holds 65,025 bytes. A song's tags
  are short text and stay far below that; tags that would need another page are not
  written on the way out either.
  The entries below about an app that holds part of a song apply to those. A download or
  a conversion that is fetched whole first still tags its own copy, which differs from the
  file an app was streamed. A conversion streamed as the audio arrives is fed that very
  file, and that file is what a kept song is. So does a catalog song played before it is in the library when its tags were
  not ready a quarter of a second after the add-on's first answer, or the catalog could
  not give its album, or the album would complete one of your own.
- A play of a song in final form continues only with the same track at the same add-on,
  because the ETag Shijhon gives names that one file. When the play's link expired and
  only another add-on has the song, a later range without a condition fails, and one with
  `If-Range` gets the other add-on's whole file. A song sent as the add-on sends it still
  continues at another add-on that has a file of the same size and strong ETag.
- A song kept exactly as it was streamed is answered by Navidrome from then on. An app
  that still names the ETag Shijhon gave therefore gets Navidrome's answers: the whole
  file for `If-Range`, 412 for `If-Match`, and the bytes it asked for otherwise. They are
  the same bytes at the same offsets.
- A request for several ranges at once (`Range: bytes=0-1,100-101`) gets the whole file
  from Shijhon, not an answer in parts.
- A song in final form is one file across an add-on's links by its track there, its size
  and its strong ETag, and Shijhon checks each new link by the file's first part and the
  first 4 KiB of its audio. An add-on that serves other audio under the same track, size,
  strong ETag and first part is not noticed. For an add-on that sends no strong ETag, two
  answers of one link that report the same size count as one file, so a file replaced
  behind the same link by one of the same size is not noticed within a request either.
- A first seek into a song with a large tag or cover of its own is slower than one into a
  song without, because the audio's place is known only once the add-on has answered a
  second time: about 0.07 s with the add-on of the tests, once for a song. So is a first
  `HEAD`. The cover itself is not read, in an MP3, a FLAC file or an M4A. A song that was
  warmed ahead, or played from its start, has no such wait. An add-on whose audio comes
  without a strong ETag gets its first seek answered by two requests one after the other.
- A play that goes on with a renewed link reads the new link's first part once, beside
  its request for the audio. With an add-on that sends no strong ETag this takes two
  requests one after the other. A link that answers as expired after that is renewed
  again, at most 16 times for one request; a file without a strong ETag is not continued
  on a new link within a request.
- An add-on that answers ranges with fewer bytes than were asked for costs one request
  for each piece, and one new link for each piece when its links give one answer each.
  When a later piece fails, or the file changed by then, the answer ends early, as it
  does when the add-on's connection drops, and the app asks again.
- An M4A whose `moov` comes after the audio: a request that includes the `moov`, as a
  request for the whole file does, waits for one more answer of the add-on before its
  first byte, because the `moov` is read and rewritten first. That was about 0.06 s with
  the add-on of the tests, once for a song. A song that was warmed ahead has no such
  wait.
- Held and kept streams (`keep_streamed_audio`): the requests of a play are joined into one
  file only when the add-on gives the same file a strong ETag, or within one link; an
  answer whose size the add-on does not tell is held only when it is the whole song alone,
  its end told by its framing (chunked, or HTTP/2). At most 16 songs
  are held at once (4 GiB with the whole songs waiting for the library), each until it has
  been unused for an hour; past that the least recently used goes, and a later seek of it
  goes to the add-on again. A kept song stays in the add-on's container
  (FLAC, M4A, MP3, Opus, Ogg Vorbis,
  Speex, WAVE, AIFF, DSF, TrueAudio, Monkey's Audio, WavPack, Musepack, WMA, Matroska);
  audio in a container whose length Navidrome does not read goes in as the same audio in
  one that tells it: raw ADTS AAC in an M4A, Ogg FLAC as a FLAC, and a fragmented MP4
  (kept or downloaded) as a DASH song's is - FLAC as a FLAC, MP3 as an MP3, anything else
  in an ordinary M4A. A Matroska song with several artists goes in as the same audio in its
  codec's own container because ffmpeg cannot write the separate tag values. If local
  tagging, stream copying or Navidrome's verification fails, the placeholder remains.
  TrueAudio keeps streaming from the add-ons where Navidrome does not
  index it (the pinned macOS build). Downloads still put only FLAC, M4A, MP3, Opus and
  Ogg Vorbis in place. A catalog song streamed before it is in the library is kept
  only when it is added within half an hour.
- Two songs an app loads at the same moment are both played from the start only when their
  requests reach Shijhon within 0.05 s of each other; further apart, the later one is a
  fetch ahead until the app reports it, which some apps do only seconds later. So is a
  song an app starts within half a second of another one. The order the requests came in
  decides which is which: a start waits up to half a second for the same app's earlier
  requests whose credentials are still being checked, and after that it is decided
  without them. Reports and saved queues belong to the account: another device's report
  of a song makes this app's fetch of it a play.
- A seek in a song Shijhon holds only in part (the app left early, it read only what the
  app asked for, the disk was too slow or full to hold it, or it was not held), once the
  song's link expired, needs a new link to the same file: the add-on the play started at
  first, then the others. A new link to a file without a strong ETag is taken only when its
  first bytes are the play's; when the play never read them (it began in the middle, after
  a restart), such a link is not taken. When none is taken, the request gets an error
  answer, which a web player reports as a media error.
- Which file an app's play is of is remembered in memory, for each account and app name.
  After a restart of Shijhon, or when the same app under the same account began the song
  anew with a request for the whole file, the rest of a song that went into the library
  while it played is recognized as the add-on's file only when the request names that file
  by its strong ETag, as browsers do. A request that names no file then gets the library's
  copy, which is another file, and a web player reports a media error; so does one for a
  song whose add-on sends no strong ETag. The same holds for an app that asks for a song's
  start again after Shijhon let the play's file go: a day after its last use, once 64
  newer songs are held or 4 GB are used, or at a restart.
- A start of a catalog song that is not in the library yet is routed again when the
  song's link has expired (after 30 minutes) or failed, so it can come from another file
  than the one an app loaded ahead.
- A song an app fetches ahead goes to the plan's first add-on that can be asked: when it
  cannot serve the song, the fetch is routed one add-on at a time, and one that waited out
  its turn fails, so the song starts cold when played.
- A stream keeps the add-on connections it started with until the next change of the
  add-on settings more than `pin_ttl_seconds` later, or until Shijhon stops.
- A `HEAD` of a song without a link takes one of the user's lookup turns, so an app that
  probes and then plays can wait behind its own lookups.
- Archive downloads that Navidrome does not start answering within 20 seconds fail with
  HTTP 502.
- The minimum audio quality covers streams, downloads and direct play through the
  transcoding extension. A song whose file is below the listener's minimum still plays
  its file when the app asks for a conversion the add-ons' audio would need, and through
  the OpenSubsonic transcoding extension when the app's decision has a bitrate limit or
  converts, or its profile does not name the add-ons' format (an M4A's codec is not read:
  the app must play AAC and ALAC). After a restart, until the app asks for a new decision,
  its earlier direct-play decisions play the file
  ([audio quality in detail](settings.md#audio-quality-in-detail)).
- Shares: only the first 20 placeholders of a share get their audio when its link is
  opened. An archive still containing silent placeholders is refused with HTTP 503;
  a later request can prepare the next batch.

## Music imports

- An imported song is upgraded only after a plain play by its importer (a stream, or a
  transcode stream at original quality). A play that needs a conversion, a download, the
  jukebox or a share link, or a play by someone else, does not upgrade it. The add-ons'
  audio replaces the file only when its format can carry the file's tags (any Shijhon
  writes and Navidrome reads, not raw AAC), the imported file is not Matroska or Shorten,
  and Navidrome keeps the song's identity and details for it (a recording date only an
  MPEG-4 or WMA file cannot hold is such a detail); otherwise the file stays as it is.
- A catalog song playing an import's audio whose file goes missing (a restore from a
  backup that leaves the placeholder folder out) plays from the add-ons again until the
  import's audio is put back: within a minute, or at the next import activity.
- An import's audio goes into a catalog song only in the swap's formats. Imports in other
  formats (WAVE, AIFF, WMA, APE and the like) linked to a catalog song stay plain links:
  the song keeps playing from the add-ons.
- A WAVE file's RIFF INFO tags are not read. The review reads its ID3 tags only; a WAVE
  file tagged only in RIFF INFO counts as having no album name.

## Library writes and the cleanup

- A catalog release can conflict with an existing album. Shijhon checks whether it can
  safely add missing tracks to one existing album. Preparation stops when several albums
  fit, when the one that fits - or your album of the same name that is the release's
  album - is one an administrator chose not to complete, needs a look or is completed
  from another release, when your album is complete by its files' track totals and the
  release is an edition of another name, or when it cannot take the release, when
  Navidrome would put the release's songs into another of your albums (the same album
  artist and album title, apart from letter case and the kind of quotation marks and
  dashes, and the same release date), when searching your library for the artist and the
  title finds over 20,000 albums, or when neither can be searched (one letter each).
- A completed album keeps its edition once anyone has used a song added to it, and it can
  no longer be left with only its own songs. A play, a favorite, a rating, a playlist
  entry, a play queue, a bookmark, a share, a stream or download Shijhon served, or
  downloaded audio in a song's place counts, also when it has ended, as for the cleanup.
  The edition is then changed for none of its songs. For an album songs were added to,
  both actions also need Navidrome's usage records (the
  [usage export](../deployment.md#the-usage-export)), as the cleanup does. The editions
  offered are those the album's match considered. The Library page knows of the uses
  Shijhon recorded itself; a use that only Navidrome's records show so far is found when
  the action runs, which then changes nothing.
- After an album's edition is changed once songs were added, starring, rating, queueing or
  reporting a play of an old song answers "not found", and adds nothing, until the app
  has loaded the album again and uses one of the chosen edition's songs; the chosen
  edition's songs are added on that use, not with the change. Then a song both releases
  have under the same number and title has its old ID again, also when the recordings
  differ ([how it works](../how-it-works.md#completing-albums-you-own-part-of)). Before any
  song was added, the old edition's catalog songs an app still holds are refused when they
  are used, until the app has loaded the album again.
- Songs added to an album that an administrator then chose not to complete are taken out
  without a record of them: a use of one of their old IDs finds no song. The same holds
  for songs the cleanup took out of the album earlier, and, after Change edition, for
  another edition's.
- An album an administrator chose not to complete hides every catalog album of its name
  and artist in searches and on artist pages, whatever its edition; one of another name
  ("... (Deluxe Edition)") follows the usual edition rules. The catalog's songs of it still
  show in song results, top songs and radio, and using one is refused.
- An album that is not completed has no edition to choose, and Don't complete is not
  offered for it: only Check again (and Complete again after Don't complete). Adding its
  missing songs to the library is the way to complete it by hand.
- A completed album whose own files changed after songs were added to it waits under Needs
  a look only once a linked song of yours is gone from it (removed, or moved to another
  album); a retag that keeps the songs' IDs is not noticed there. An album found complete
  is matched again when its number of songs changes, and a retag with the same number of
  songs is noticed only when it is looked at again, a week or more later (50 such albums
  a run of the background check).

- The cleanup stops when one release is out of step: if Navidrome's records lack the songs
  of a release that looks unused (a placeholder deleted in Navidrome's interface, say),
  nothing is taken out until that release is used or removed. The Cleanup page and the log
  name it.
- A Navidrome restarted with purging on while Shijhon waits for its scanner (up to two
  minutes) is not noticed before the scan starts.
- Paths are checked for symbolic links when they are checked, not held against a change
  afterwards. Exploiting that needs write access to the library folder.
- A use made in Navidrome directly of a release already taken out does not add it back.
- A completed album whose edition was changed after songs were added: Shijhon holds back
  and refuses the uses of the old release's songs that reach it. A use made at Navidrome
  directly (its own website, another proxy) is not seen, and neither is one by an account
  without access to Shijhon's library, whose requests go to Navidrome as they come. Such
  a use made after the last look at who uses the songs lands on a song that is gone, and
  that stays possible for as long as Navidrome keeps the missing song: until someone uses
  the chosen edition and its songs are added, and for good after that for a song the new
  release does not have under the same number and title.
- After such a change of edition, an album of yours that was a part of the old release and
  now has another title or artist than the completed album keeps saying so until it is
  matched again; albums of the same title and artist are decided anew with the change.
- In `dry_run` mode the daily check still completes removals and add-backs that a stop
  left half done.
- Every hour Shijhon puts the placeholder back where downloaded audio is gone, but not
  with `delivered_days` and `delivered_gb` both 0, and not when more than ten files and
  more than half of all downloaded audio are missing at once (a disk that is not mounted,
  or a library restored from an older backup).
- After a stop in the middle of a file swap: an unreadable backup
  (`<placeholder folder>/.staging/backup-<song ID>.*`; the log says "a backup of its
  delivered audio cannot be read") keeps that song from being downloaded or converted
  until it is made readable or removed. Downloaded audio in no backup ("is in none of its
  backups") is put right only when the song's own placeholder is in its place.
- During a full Navidrome scan, a completed album can show the song count of one of its
  two folders, and adding songs to an album meanwhile can fail and is tried again later.
- Songs written ahead of use by an earlier version (with its library pass on) and never
  used stay in the library after the upgrade; the cleanup takes them out when it is on.
- A stop signal that meets a restart's last moments can exit with status 75 where a stop
  would exit with 0, so a supervisor that restarts after a failure may start Shijhon
  again.

## Catalog and views

- A catalog that neither answers nor fails makes searches wait the whole
  `[search] budget_seconds` until its own timeouts end the lookups.
- Top songs are the catalog's first 10, after the ones Navidrome has. A catalog song
  shows as the library's own where the album match links it, so a wrong match shows there
  too.
- A radio holds at most 50 similar songs, and an artist has at most 15 similar artists
  of Shijhon's; for music in your library Navidrome's own songs and similar artists may
  follow them. A similar song the catalog lacks is in a radio only when your library has it
  under the same artist and title, and that artist has an album of their own there. An
  artist's and an album's radio are made of the catalog's top songs, so with a catalog that
  has none they are empty (for music in your library, Navidrome's own radio) and a song's
  radio is not filled up. An item of an add-on's catalog that is not the catalog in use
  gets Navidrome's empty answer. A library artist's similar artists are found by the
  artist's name, and those your library has show without your own marks, such as a
  favorite, unless Navidrome lists them too.
- At the daily cap on adding, a person still hears catalog songs that play as plain
  streams; those plays are not recorded, because recording one would add its release.
- Artists who share a name: if the catalog has several artists of the name of an artist
  in your library, Shijhon looks at the first three and takes the one that shares the most
  album titles with your library, or none if none shares any.
- `unstar` with the catalog ID of an album whose missing songs are not added yet changes
  nothing and answers "ok". A library artist added to search results by name carries no
  favorite or rating.
- The catalog of an add-on: albums are found by their titles alone. Adding a song
  without an album link looks the album up first; one whose album is not found cannot be
  added, and adding many at once can stop part of the way. An artist opened from a song or
  an album is found by name. Under the same name, a service that keeps the manifest `id`
  of the one before is asked for the old track IDs.

- New releases are added to the lists of newest albums (`getAlbumList2` and the
  folder-based `getAlbumList` with `type=newest`). An app that syncs the whole library through that list keeps the new
  releases as albums until its next sync after they left.
- New releases and taste: plays from before Shijhon's play log began come from
  Navidrome's play count of the 500 albums played most recently, dated at the album's
  last play, since Navidrome keeps a count and the last play of an album, not each play.
  Song ratings are read once a week, so a rating set in an app that bypasses Shijhon
  counts from the next read. JSONP and `HEAD` requests
  get Navidrome's own list, as searches get no additions there. An account whose saved dashboard sign-in Navidrome no longer accepts
  is not checked until it signs in again, and its saved list stays meanwhile.
- Track lists read again by the background check: only added tracks and corrected lengths
  are applied, and a length only for a song that has no audio yet. A changed title,
  artist, ISRC or explicit mark and a renumbering are counted and left, and a track the
  catalog puts where a song of the album already is, is not added. A new track with the
  title of a song the album has is not added when no ISRC tells them apart, also when it
  is another recording. Albums shown complete whose songs are not added yet keep the
  track list of their match, and releases added from another catalog than the one in use
  are not read again. A release whose tracks all got new IDs at the catalog is left as it
  is.
- A catalog track asked for by a new ID the catalog gave it (a star or a playlist entry
  of it) is added to its album beside the song it already is there.

## API parity and security

- Catalog results appear in the API's ID3 methods (`search3`, `getArtist`, `getAlbum`,
  `getAlbumList2`, `getStarred2`) and in their folder twins (`search2`,
  `getMusicDirectory`, `getAlbumList`, `getStarred`), with the same IDs. Navidrome 0.65.0
  answers the folder methods from its artists and albums, not from the file system: an
  artist's directory lists its albums and an album's its songs. `getIndexes` lists the
  library's artists only, as `getArtists` does. An artist's directory lists the selected
  library while the artist's page lists every album
  ([library visibility](library-visibility.md#reads-covered-by-the-adapters)), so a
  catalog album in the library that the selection hides is a catalog entry in the
  directory and the library's album on the page.
- In the folder methods, the catalog's editions of an album you own are told apart with
  the release type that Navidrome's ID3 answer gives for it. When that answer cannot be
  read, or a selected search lists an album beyond the first hundred Navidrome finds, the
  album counts as one of unknown type, and a catalog album of the same name is hidden.
- Under a path prefix whose path differs from Navidrome's `BaseURL`, Shijhon maps request
  paths and Navidrome's redirects, but does not rewrite what Navidrome writes into its
  pages and answers. Navidrome's web interface and share pages then name Navidrome's own
  path, and image addresses and share links need Navidrome's `ShareURL`
  ([deployment](../deployment.md#under-a-path-of-your-address)). MCP clients that look
  for OAuth metadata only under the prefix, and not at the two standard paths at the
  root of the host, cannot connect.
- Music API answers, including catalog views, errors, covers and add-on audio, use
  Navidrome's CORS policy. Browser apps on another origin can read them; preflight
  requests are answered by Navidrome. Dashboard and sign-in origin checks remain separate.

- JSONP answers and answers to `HEAD` apply personal library filtering, but omit catalog
  additions and complete counts before preparation
  ([library visibility](library-visibility.md#reads-covered-by-the-adapters)). A catalog
  item asked for as JSONP gets Navidrome's "not found".
- "Audio unavailable" errors carry `type: "shijhon"` and no `serverVersion`. Extended
  answers lose `ETag` and `Last-Modified`.
- An add-on's JSON answer is decompressed before its size is checked: the 1 MiB limit
  applies to the decompressed data as it arrives.
- The marks of saved values (which host a value belongs to, which may be shown) are
  unsalted hashes alongside the values.

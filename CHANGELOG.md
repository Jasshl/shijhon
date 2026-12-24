# Changelog

## 0.13.0

- Discovery mixes can find related artists through Navidrome, your catalog and
  Last.fm. You can also install an adapter just for recommendations.
- The Library page names missing songs on completed albums. Shijhon can replace them
  from the catalog after confirming the recordings, or you can keep the album as is.
- One library per account, Your library, replaces Original imported library, Shijhon
  library and All. It holds what you keep: your imports, the songs you favorite, the albums
  you favorite and the albums you add on the Collection page, in Search catalog or
  through an agent. Playing, rating, playlists, downloads, shares and bookmarks
  no longer bring music in, and taking back a favorite takes out what it brought. Custom
  libraries stay.
- With Your library, album lists in your apps show the albums you keep as albums by
  default, so a favorite song no longer brings its whole album into them, and the artists
  you favorite show in the artist list. The Collection page can list every album with a
  song you keep instead.
- The Collection page's Show filter has Recently played: the catalog music you played in
  the last 90 days that your library does not hold.
- The cleanup keeps releases that someone added, favorited, imported songs of or chose by
  hand. A playlist entry, queue, bookmark, share, a rating of two stars or more and a recent
  play keep a release only while they last, and one star keeps nothing.
- A catalog album or song credited to several artists, on an artist's page, in search
  results or among new releases, lists each of them when the catalog names one, so apps
  can open every artist. A band's name stays one artist.
- On the Collection page, Recently played lists the last played first, and Earlier
  additions can be sorted with what you play and favorite most first. Playlist import
  review lists an ambiguous entry's choices with the original release first, and discovery
  mixes spread their new songs among the familiar ones instead of starting with all of them.
- The New releases page shows whom you follow and why. Up to 20 releases lead the newest
  albums in your apps, with at most two per artist.
- Home shows your mixes, playlists waiting for review, suggestions and recent plays.
  Start a ready-made mix or build one from artists and songs you choose.
- Home shows why playlist requests failed. Dismiss one failure or clear them all
  and retry later from Playlists.
- **Find that song again** on Home searches your plays and published mixes, including
  older editions. Hidden Gems finds unheard songs even in large listening histories.
- Search catalog opens the artist you chose and links songs to their albums.
  Downloads shows running playlists first and lists every failed song and its reason.
- Play full songs in the dashboard and seek to any point.
- Install the dashboard as an app from your browser. It opens on Home.
- Discover Weekly favors lesser-known artists across your tastes. Leads are
  new to you, and familiar artists can still appear as guests.
- Replace a pick before publishing, keep a copy of a mix or restore
  a previous edition. New from your artists can drop played songs daily or keep
  them for the week.
- Hide a song for 30 days or indefinitely, or exclude listening to individual songs
  and a playlist’s current songs from your taste without losing your history.
- Ratings now guide suggestions and radio. One star hides a song, album or artist.
  You can turn off ratings or learning from listening in Discovery settings.
- Shijhon keeps plays, skips and suggested songs for a year and now-playing reports
  for 90 days. Removing the account removes its records.
- Reconnect agents to share taste, suggestions and playlist feedback. Reading
  ratings and changing your suggestions each need separate permission.

### Upgrading

- Make a backup set before upgrading.
- Database schema 57, upgraded at startup. Your library takes over your choices on the
  Collection page; where the old libraries disagreed, the one your apps used decides.
  Music your apps showed that Your library does not hold goes to a new custom library,
  Earlier additions, so nothing is lost. It doesn't keep music from the cleanup, and
  music the cleanup took out comes back when you use it. Apps on a removed library switch to Your library,
  and apps on a custom library keep it. Older versions refuse the upgraded database.
- For new releases, Shijhon now uses your listening habits and favorites to decide
  which artists to follow. This replaces **Most played artists followed**
  (`new_releases_most_played` in the configuration file).
- The usage export's format changes. If it runs from its own timer, update Shijhon first
  and the timer's image after it, and go back in the reverse order
  ([details](docs/reference/advanced-deployment.md#the-usage-export-in-detail)).

## 0.12.1

- Radio and similar artists answer again when Last.fm refuses an account's key, from
  the first request on, and also for a song whose artists share one joined name. An empty
  answer is no longer kept for a day.
- When an add-on answers that it is busy, Shijhon asks again after the wait it names
  instead of treating the catalog as down, so radio and searches keep their catalog songs.
  A radio that needs many catalog songs keeps what it found when the add-on stays busy,
  slow or rate limited, a saved radio answers at once, and a radio for a library song no
  longer waits up to a minute for Navidrome's own answer.
- Radio and imports ask the catalog for fewer things, so a catalog with a request limit is
  reached less often, and when it is, agents and the dashboard say the catalog is limiting
  requests instead of that it did not answer.

## 0.12.0

- Shijhon now works with Navidrome 0.65.0, and only with it. The Compose file starts
  Navidrome 0.65.0 from its official image, `navidrome/navidrome`, and the NixOS module
  expects 0.65.0 from Nixpkgs. Make a backup set first, then update Shijhon and Navidrome
  together: on NixOS, update Nixpkgs in the same switch, and with a Navidrome you run
  yourself, stop both, update both and start them again. Navidrome updates its own
  database when it starts, and albums, songs, favorites and playlists keep their IDs.
  Until Navidrome is updated, Diagnostics and `shijhon check` say it is too old. If you
  stay on Navidrome 0.64, stay on Shijhon 0.11.0.
- Leave your library's "Album grouping" setting in Navidrome as the update leaves it.
  Navidrome 0.65 keeps the grouping a library already had, and changing it gives albums
  new IDs, so apps lose albums they saved. Shijhon follows the grouping each library uses.
  When it changes, Shijhon pauses adding music and says why on the Diagnostics page, until
  you set it back or keep the new one there.
- In a new library, Navidrome no longer keeps two albums of the same name and artist apart
  by their release date. In a library grouped by folder, Shijhon adds catalog albums but
  doesn't complete your albums.
- Navidrome's "Recently added" now follows when albums first appeared in the library, so
  its order changes once after the update.
- Apps can sign in through Shijhon with an API key made in Navidrome.
- Songs converted to MP3 while they play now tell the player their length, as Navidrome's
  own conversions do.
- With sign-in by a reverse proxy's header, Shijhon ignores that header on requests that
  another site started, as Navidrome now does.
- A rating outside 0 to 5 gets Navidrome's error and no longer adds a catalog album.
- An album or single you own no longer shows a second time from the catalog when the
  catalog's title adds a guest or "- Single". Favoriting that catalog album or adding its
  song to a playlist now uses your own copy instead of failing.
- An album credited to several artists is listed under each of them, also when a song
  has a guest or was split earlier, and downloaded audio gets each artist too.
- When your own file of a song joins an album Shijhon completed, the song Shijhon added
  for it goes, so the album no longer lists it twice. One that someone favorited, rated,
  bookmarked, shared or put in a playlist stays.
- An administrator can list an album with a joined artist name under each of its artists
  when no catalog confirms them, from the end of the Catalog page.
- Last.fm now answers only API keys whose account has Last.fm Pro. A key it refuses no
  longer stops radio: those people get ListenBrainz's similar songs instead.
- On **Playlists**, each person chooses where their listening history (Navidrome's plays,
  ListenBrainz or Last.fm), similar songs (ListenBrainz, Navidrome's own or Last.fm) and
  tags (MusicBrainz, Last.fm or none) come from. The free sources are the defaults, an
  account that used a Last.fm key keeps Last.fm, and the page says when Last.fm refuses a
  key. Tags already fetched from Last.fm stay in use.

## 0.11.0

- Each release is published as an image for Linux on x86-64 and ARM64,
  `ghcr.io/jasshl/shijhon:<version>`, and the Compose file pulls the image of its release
  instead of building one. `setup.sh` builds the image from the checkout only with catalog
  adapters, in a checkout that is not a release at its tag, or with its new `--build`
  option, by adding the new `packaging/compose.build.yaml` to `COMPOSE_FILE`. An update is
  now `git checkout` of the new tag, then `docker compose pull` and `docker compose up -d`.
  The image lists the Python and Debian packages it holds in `/usr/share/doc/shijhon/`, and
  each release on GitHub has the same lists. The install guides check out the latest
  release's tag, and the README says that Shijhon needs a Linux host.
- A demo add-on built into Shijhon gives a first look before you have add-ons of your
  own: a catalog and audio of netlabel releases at the Internet Archive whose uploaders
  declared a Creative Commons license, NonCommercial ones included. It is added by its
  address and used like any add-on
  ([the demo add-on](docs/add-ons.md#the-demo-add-on)). Albums an add-on added stay
  when it is removed; the cleanup takes out those nobody used
  ([after removing an add-on](docs/add-ons.md#after-removing-an-add-on)).
- `packaging/compose.demo.yaml` is a throwaway first look: a new Navidrome with an empty
  library and Shijhon, whose Add-ons page walks you through the demo add-on, on this
  machine only, removed with one command ([quick start](docs/quick-start.md#a-first-look-without-your-music)).
- On a new installation the Add-ons page opens with the three steps to music from outside
  the library: add an add-on, choose its catalog, play a test song. It says where add-ons
  come from, shows the demo add-on's address to start with, ticks each step when it is
  done and goes away once all three are.
- **Play a test song** on the Add-ons page checks the add-ons without an app. It searches
  the catalog for what you type, asks the add-ons for the first song as a play does, and
  shows which add-on sent audio, how fast and in which format, with the song's first
  seconds in a player. A song that plays there and not in an app points at the app's
  setup, not at the add-ons. Nothing is added to the library
  ([add-ons](docs/add-ons.md#play-a-test-song)).
- Choosing a catalog takes one step. The Add-ons page marks the add-ons that supply a
  catalog, and while none is chosen it says so and offers **Use its catalog**, which saves
  the choice and restarts Shijhon. The Catalog page chooses the catalog with one list,
  saved once, offering only add-ons that have a catalog, with adapters marked "(legacy)".
  Switching to another add-on keeps a confirmed catalog identity only when the new add-on
  declares the same one.
- Setup ends with the address apps use on the network and says to add Shijhon in each
  app as a Subsonic (or OpenSubsonic) server, not a Navidrome one. It no longer asks about
  catalog adapters (`--adapters` still installs one). Diagnostics shows the same address
  and sentence, and each add-on or catalog problem there links to the page that fixes it.
- `setup.sh`'s last line sends you to the Add-ons page's **Use its catalog** button.
- `shijhon check` says whether apps can use your library through Shijhon and what is not
  ready yet, with what to do about it: Navidrome taking Shijhon's service account, the
  configured library, its first reading, whether catalog albums can be added, the catalog
  and the add-ons' audio. In Docker, run `docker compose exec shijhon shijhon check` in
  `packaging/`. Setup ends with this check and lists the steps left when something isn't
  ready.
- `/health` answers health checks and uptime monitors without signing in: `200` once
  apps can use the library, `503` before, with a few states and no addresses. The Compose
  file's health check uses it, so `docker compose ps` shows Shijhon as healthy once apps
  can use the library. On NixOS, the service is active once Shijhon answers.
- Diagnostics shows **Catalog additions paused**, with the reason and what to do, in place
  of a green Navidrome tile when nothing can be added to the library, also when Navidrome
  doesn't show its configuration. It also says when Navidrome refuses Shijhon's service
  account or the library isn't found or ready yet.
- Diagnostics has **Copy report**, which copies a plain-text report for a bug report, built
  from fixed fields only: the versions, how Shijhon is installed when it knows, the checks,
  each add-on's state and the kinds of recent warnings and errors, without what they named
  (songs, folders, add-ons, addresses). The bug report form asks for it.
- Diagnostics lists **Connected apps** of the last day by the name each app gives itself:
  when it was last seen, whether it browses by artists and albums or by folder, whether it
  has opened views that show the catalog's results, and whether it searches the server or
  probably a copy on the device.
- Recent starts on the Diagnostics page now follow a play past its first byte. Opened, a
  start shows how its first answer ended, and each later request of the play: a seek, or a
  resume where its range begins at the byte where the last answer stopped, with the range
  the app asked for. It also shows whether the copy Shijhon holds, the add-on's link, a new
  link from the add-on or Navidrome answered it (also once the song was kept and Navidrome
  serves its file), how long its first audio took, and how much was sent before the answer
  ended, the app disconnected or the delivery failed. It shows what Shijhon sent, not what
  the player decoded. Each play has an ID of its own, keeps its newest 24 requests, and is
  kept in memory only. A request is noted only after its first audio has gone out, and
  seek times measured before and after were similar.
- The project's continuous integration pins its actions to commits, builds the image on
  both platforms, and sets up a new installation on Linux with `setup.sh`, then searches
  and plays a song through it. Issues on GitHub start from a bug report form, which asks
  for the versions, the installation, the app and what Diagnostics shows, or from a
  feature request form.
- Backup sets of everything that has to agree: Shijhon's database, Navidrome's database (its
  song IDs, favorites, playlists and plays) and the placeholder folder, as of one moment,
  with Shijhon's configuration file and a manifest of versions, counts and checksums. A
  backup job of its own makes them - the `backup` container in Compose, the `shijhon-backup`
  unit on NixOS - reading the stores and writing only its own folder; Shijhon pauses its
  library writes for the moment (about 30 ms; plays, searches and pages go on) and shows
  the job's last result on the Diagnostics page. A set counts only when all three parts are
  in it and checked against each other. The job is off until you turn it on
  (`COMPOSE_PROFILES=backup`, or `services.shijhon.backup`), with a daily schedule and the
  newest seven kept. It replaces `shijhon backup`'s earlier copy of Shijhon's database alone
  (its `--database` and `--to` options are gone).
- `shijhon practice-restore` (in Docker, `packaging/practice-restore.sh`) follows the restore
  steps with a set into a throwaway scratch copy, migrates Shijhon's database there, starts a
  throwaway Navidrome on it without a network (on Linux, or in Docker) and checks a favorite
  and a playlist as their owners and a placeholder's audio, without touching the
  installation. The deployment and NixOS guides have the restore steps, and how to keep a
  recovery point of music imports, which are not in a set.
- Partly owned albums are completed only when they are used. An album you own part of is
  shown complete as soon as Shijhon matches it, and its missing songs are added to your
  library the first time someone plays, stars or saves one of them; nothing else adds
  them, whatever was configured before. When several editions fit, Shijhon picks one,
  and when the best one can't be used safely it tries the others. Until someone uses an
  added song, an administrator can choose another edition, which is added on the album's
  next use like the first, or **Don't complete** the album; after that the album stays as
  it is. For an album left with its own songs, search results and artist pages no longer
  show any catalog album of the same name, nor its songs; an album shown complete hides
  the catalog's card of the edition it is completed from, also right after its edition
  changed. Songs added to complete one of your albums no
  longer count toward your daily limit, also before Shijhon has matched the album. Track
  lists of albums with added songs are now read again and updated on every installation:
  new tracks, and corrected lengths of songs that have no audio yet. An album found
  complete is matched again when its files change, and a completed album whose own files
  changed waits under **Needs a look**.
- The Library page is rebuilt around this: one switch, a status line, **Needs a look**
  (only albums Shijhon can't complete safely), **Completed albums** (searchable, with the
  edition, whether songs were added, **Change edition** and **Don't complete**) and **Not
  completed** (with **Check again** and **Complete again**; albums that are not completed
  can't be completed by hand). **Only albums I can still change** lists the completed
  albums whose edition can still be changed or that can still be left with their own
  songs. An album whose edition is fixed because someone used one of its added songs says
  so, with the use, for example "Edition fixed: an added song was played or downloaded".
  The remaining tuning settings are under Advanced settings and Rarely changed.
- Removed: the library pass's modes and its dry run, the fill policy, the automatic pick
  setting, the review list's Fill and Keep as is, and the `shijhon fills-undo` command
  (see Upgrading for the settings to take out of your configuration file).
- The administrator's agent tools `get_review_list` and `settle_review_album` are renamed
  `get_album_completion` and `change_album_completion`, with the actions
  `change_edition`, `dont_complete`, `check_again` and `complete_again`; the server status
  reports `albums_needing_a_look`. Playlist errors no longer send people to the Library
  page; they name the album and say an administrator can look at it.
- The Collection page opens with the library your apps show and a **Change** button that
  opens the libraries. Filters apply as soon as they change, Source and Sort are under
  **More filters**, and **Import music** shows only while music uploads are on. The note
  under **Everything on the server** now says what adds a catalog song's album to your
  Shijhon library: your app's report that the song is playing, a favorite or a playlist
  entry. The README, [how it works](docs/how-it-works.md#placeholders) and the Collection
  guide say the same, and name the favorite as the action that works in every app, since
  a stream alone adds nothing.
- **Search catalog** on the Collection page lets every account find catalog albums on the
  dashboard, see an album's songs and press **Add to my library**. It is for listeners
  whose apps can't search the catalog themselves. Adding uses what agents add with: the
  daily cap applies, a form sent twice adds once, and the page says how each album went.
  The app shows the album after its next sync
  ([collection](docs/collection.md#search-the-catalog)).
- **Licenses and credits**, under **More** on the Collection page, lists the albums in the
  library that have a declared license, a page at a time: the album's credit, a
  credit for each song by another artist, the license as its add-on passed it on and the
  release's own page. The files Shijhon writes for such an album carry each song's credit
  in their copyright, license and comment tags. Add-ons with the
  full-catalog extension can name an album's `license`, `licenseUrl` and `sourceUrl`
  ([the add-on protocol](docs/reference/add-on-protocol.md#fields)).
- Apps that browse by folders now get what apps that browse by artist and album get.
  Searches (`search2`) show catalog artists, albums and songs after your own, an artist's
  folder lists the catalog releases you don't have, a partly owned album's folder shows
  the complete album, album lists and favorites count it complete, and the newest albums
  begin with your new releases. Catalog items keep the same IDs in both kinds of app, so
  they open, play, and can be starred or added to playlists in the same way.
- Shijhon can be hosted under a path of your address, such as
  `https://example.com/music/`, behind a reverse proxy that passes the path on. Set
  `[server] path_prefix`, and give Navidrome's own `BaseURL`, if it has one, as the path
  of `[navidrome] url`. Apps, audio, covers, shares, the dashboard, sign-in and agent
  access work under the prefix, and the dashboard's cookies are limited to its path. With
  the Compose file, `SHIJHON_PATH_PREFIX` in `.env` puts Navidrome under the same path;
  the NixOS module does it from `settings.server.path_prefix`. Navidrome's web interface
  needs the same path on both
  ([deployment](docs/deployment.md#under-a-path-of-your-address)).
- A radio started from a song, an album or an artist in your library now brings similar
  music from the catalog too, the same way a radio from a catalog item does. Its songs are
  the ones ListenBrainz and Last.fm list as similar, in their order: songs you have play
  as your own, the others as catalog songs, and Navidrome's own radio fills it up when
  fewer are found. The first radio from an item answers as soon as its first songs are
  found, in their order: as many as the app asked for, or the first ten when the catalog
  is slow, and placeholders come at once from your library. When few or no similar songs
  are known, it starts with those and the artist's own top songs as soon as that is clear,
  rather than waiting for the rest. It never waits longer than
  a search, the rest is found in the background, and after that it answers at once. A
  saved radio is made again in the background after a day (`[search] radio_max_age_days`,
  on the Catalog page), and an app that asks for a few of its songs at a time gets them
  picked at random from its most similar songs instead of the same first ones each time
  (`[search] radio_varied_picks`, on by default). An
  artist page from your library also shows similar artists you don't have yet, from its
  second view on, while its biography and pictures stay as before.
- A random song list for a genre, which some apps ask for to fill their queue, now answers
  in a moment in a large library, where it could take several seconds.
- Playlists lists every Shijhon playlist of the account in one list, tagged by how it was
  made. **Describe a playlist** shows its form only when server AI is set up, and people
  who are not administrators no longer see an agent card while agent access is off.
  Progress on playlist, import, Downloads and New releases pages updates by itself.
- Each Server page's advanced settings are sorted by how often they are needed, with
  inner workings under **Rarely changed**, and four pairs of rows that describe one thing
  share a row. **Find a setting**, under Server in the sidebar, finds any setting by its
  name, key or description and opens it. No setting changed its name, value or default.
- After you sign in to the dashboard, **Playlists** and **Downloads** no longer ask for
  your Navidrome password, and Shijhon reads the Last.fm key set up in Navidrome without
  it. Music imports and connecting an agent still ask you to sign in. After a password
  change in Navidrome, one new sign-in renews both pages; Downloads take it up at your
  next **Prepare audio** or **Resume**, and never offer Navidrome a copy from before the
  change. That sign-in, on the dashboard or while connecting an agent, also signs out your
  other dashboard sessions: requests they sent just before take nothing of it up, and a
  sign-in with the old password that Navidrome accepted just before the change makes no
  session. **Connect downloads** connects Downloads again after a disconnect, and
  **Disconnect downloads**, shown while Downloads hold a copy of your sign-in, also works
  while Navidrome refuses or can't check it. Forgetting your playlist settings
  also forgets the saved sign-in and disconnects Downloads, so you sign in again before
  making playlists on the dashboard. Switching the Last.fm key source no longer carries
  the previous key over.
- Pages that update by themselves keep the keyboard's place. A button, a link or a folded
  part that has focus keeps it when its part of the page is refreshed, so Tab and Enter
  work while progress goes on; before, each refresh sent the focus back to the top of the
  page. A part with a field in use still waits until you leave the field.
- A song streamed from an add-on is now sent as the file that goes into the library. For
  MP3, FLAC, M4A, Opus and Ogg Vorbis from a direct link, and for a DASH song that Shijhon
  joins before it answers, the song's tags are written in while it is streamed, and with
  **Keep streamed songs** on exactly those bytes are kept. An app that holds part of such
  a song therefore meets the same file at the same offsets after it was kept, from the
  library and after a restart of Shijhon. The file has its own size and ETag from the
  first answer on, and it carries a few kilobytes of reserved tag space, so tags that
  change before the song is kept are written without moving the audio. A catalog song
  played before its album is added is sent the same way, with the tags it will have.
  Other formats, downloads and conversions fetched whole first work as before.
- A DASH song served at once, the default, is now sent as its library file too: a FLAC
  with a seek table, an MP3 with an Info frame, or an M4A with its index first for AAC and
  ALAC, which Shijhon assembles from the segments while they arrive, with the song's tags
  in it. The library gets that very file, without ffmpeg copying the audio out, so a pause,
  a seek or a restart during the play goes on in the same file. Before the first byte
  Shijhon asks each segment for its first few kilobytes, where it used to ask for one
  byte; the first byte and seeks into audio that has not arrived yet came as fast as before
  in the tests. A song joined before it is answered is the same file.
  Segments that each hold several movie fragments, and segments that are byte ranges of
  one file on a server that answers no request for several ranges at once, are served as
  one MP4 file of the segments as before, and their library copy is copied out of it.
  Add-on authors get the library file served at once by giving each segment an address of
  its own, or by answering such requests with `multipart/byteranges`.
- A song an app streams without being told its length no longer ends normally when Shijhon
  gave up reading the add-on's answer partway, a rare case in final form: the app's
  connection breaks, as it does for every other answer that breaks off, so the app does not
  take a cut-off song for the whole file.
- Add-ons: a strong ETag on a track's audio now has to name the same bytes on every link
  to that track. Shijhon uses it to let a play go on when a link is renewed, and checks
  each new link by the file's first bytes. A link that expires while a song is streamed
  is renewed on the spot. The add-on protocol reference has the rule.
- Requests with `If-Match`, `If-None-Match` and `If-Range` for a song from an add-on are
  now answered in the order HTTP gives them, the same way for a `HEAD`, a song's start
  and a later range: 304 when the app has the file, 412 when `If-Match` names another one,
  and the whole file when `If-Range` does. A request for several ranges at once gets the
  whole file.
- A song kept exactly as it was streamed is answered by Navidrome from then on, also for
  an app that still names the ETag Shijhon gave and after a restart of Shijhon.
- Add-ons' HLS links now play. A playlist of segments in fragmented MP4, MPEG-TS or packed
  audio, whole files or byte ranges of one, plain or encrypted with AES-128, is joined into
  one file the way a DASH song is, and ffmpeg copies the audio into a FLAC, M4A, MP3 or
  Opus file without converting it (AAC, MP3, FLAC, ALAC, Opus, AC-3 and E-AC-3). From
  then on the song is like any joined song: seeks, the file in final form, **Keep streamed
  songs** and the library copy. Of a master playlist's qualities, the highest in the DASH
  quality range is chosen. Every request, keys included, goes through the add-on's limits
  and network policy. Protected streams (DRM), live streams and playlists in several parts
  (with discontinuities) are not played, and the next add-on is asked.
- A catalog song played before its album is added, from a DASH link joined first
  (`dash_start = "complete"`) or an HLS link, now carries the tags its library file will
  have when they are there by the end of the join: they are computed while the segments
  are fetched and written in at the end, so the join does not wait for them. When they
  come later, the play keeps the file it began with, and the library copy gets them. The
  DASH quality range, `dash_segments_at_once`, `dash_joins_at_once` and `dash_cache_mb`
  apply to HLS links too; `[delivery] dash = false` still turns off DASH links alone
  ([details](docs/reference/add-on-protocol.md#hls-links)).
- A stream that an app asks for in MP3, Opus or AAC, or at a lower bitrate, now starts as
  quickly as a plain stream when Navidrome would convert it. Shijhon converts the song with
  Navidrome's own settings as the add-on's audio arrives, where it used to download the
  whole song first and let Navidrome convert it, which took several seconds to half a
  minute. The answer is the one Navidrome gives for a fresh conversion, and a client that
  leaves stops the conversion at once. Such a play is a play like any other: it takes
  nothing from the hour's downloads, and the song goes into the library only when
  **Keep streamed songs** is on and the whole song arrived, as the song itself rather than
  the converted stream. FLAC, MP3, M4A, PCM WAV and Ogg FLAC sources are converted this
  way. Conversions to FLAC, seeks by `timeOffset`, M4A files whose index follows their
  audio, lossy Ogg and fragmented MP4 files (only the whole file tells Navidrome their
  bitrate), transcoding commands or player settings changed in Navidrome, and more than
  `stream_conversions` at once (4 by default) still download the song first.
- The rest of a song that an app loaded ahead stays on the file the app has, in more
  cases. With **Keep streamed songs** on, such a song goes into the library while the app
  waits to play it, and the library's copy is another file. When Shijhon no longer knew
  that the app's play had begun at an add-on (after a restart, or when the app had asked
  for the song from its start once more), the rest came from the library's copy, and a web
  player stopped with a media error that pausing and seeking did not clear. Now a request
  that names the file it holds by its ETag, as browsers do, gets the rest of that file:
  from the audio Shijhon holds, the song's link, or a new link checked against the tag.
  When that file cannot be had, the library's copy answers as a last resort; the player
  fails once and loads the song cleanly the next time. A start that an app dropped before
  its first byte no longer counts as a new play.
- A song that an app loaded ahead no longer sticks when it begins to play. A web player
  that loaded a song more than about a minute and a half before playing it asks for the
  song's start again, often without naming the file, and joins the answer to what it
  kept. That answer was the start of the library's copy, so the song stopped with the
  same media error. Now the same app gets the add-on's file from its start too, while
  Shijhon still holds that file, also for songs from add-ons that answer with DASH. A
  start that names a file Shijhon holds gets that file even when Shijhon no longer knows
  the app's play, and an app that says it already has the file gets "not modified". A
  request for the whole file, another app's request, and any request after Shijhon let
  the file go get the library's copy.
- Shijhon holds the audio it streamed for a day after its last use instead of an hour,
  for up to 64 songs within the same 4 GB, and lets the least recently used song go first.
- While a song plays from an add-on, its "now playing" entry (`getNowPlaying`) for that
  account and player carries the real format, type and bitrate of the audio being sent,
  such as MP3 at 320 kbit/s, once its first audio has reached the app. An app that reports
  what it plays under another client name than it streams under (Navidrome names the entry
  after the report) gets it on that entry too, when the report comes from the same address
  as the play begins. Song
  lists keep describing the song as before, and the entry is Navidrome's again once that
  play is over. Owned songs' entries stay as Navidrome gives them, also when a song plays
  from an add-on because its file is below the listener's minimum quality.
- An add-on that names no audio type for a song (`application/octet-stream`, and nothing in
  its link says more) now has its audio sent with the type its first bytes show, such as
  `audio/flac` or `audio/mpeg`, from the first answer on, and also on a new link to the
  same file.
- Each request's line in the log ends with the byte range it asked for
  (`asked bytes=…`), and the conditions it named the file with.

### Upgrading

- Back up Shijhon's database, Navidrome's database and the placeholder folder together
  before upgrading: the first runs after the upgrade write.
- Database schema 47, upgraded at startup. A stopped audio preparation's state is now
  spelled `canceling` and `canceled` (before: `cancelling` and `cancelled`), and a stopped
  music import's state is `canceled` (before: `cancelled`). Existing records are converted.
  Agents, MCP clients and scripts that compare these states, for example to stop waiting
  once a preparation is canceled, need the new spelling; states they saved earlier should
  be read again. Values of the removed album completion settings saved on the dashboard
  are removed. Older versions refuse the upgraded database, so going back needs the
  pre-upgrade snapshot.
- Remove `library_pass`, `auto_pick`, `auto_min_songs` and `auto_min_share` from `[fill]`
  in your configuration file: Shijhon now refuses to start with a key `[fill]` does not
  have, and names it.
- `shijhon backup` no longer has its `--database` and `--to` options; backups are made by
  the backup job, which is off until you turn it on: `COMPOSE_PROFILES=backup` in
  `packaging/.env` with Docker Compose, or the new `services.shijhon.backup` options on
  NixOS (`enable`, `schedule`, `keep`, `directory`, `user` and `navidromeDataDirectory`).
- Agents that use the administrator's album tools need their new names,
  `get_album_completion` and `change_album_completion`.
- The new `[delivery] stream_conversions` setting (4) is how many conversions Shijhon
  streams at once. 0 turns streamed conversions off, and every conversion is fetched whole
  first as before.
- The new `[search] radio_max_age_days` (1) and `[search] radio_varied_picks` (on)
  settings make saved radios again after a day and pick the songs an app asks a radio for
  a few at a time at random from its most similar ones. Turn `radio_varied_picks` off to
  get a radio's first songs in order, as before.
- Add-ons: a strong ETag on a track's audio, or on a DASH segment, has to name the same
  bytes on every link to it
  ([answers and errors](docs/reference/add-on-protocol.md#answers-and-errors)).
- With Docker Compose, update the checkout to the release's tag (`git fetch --tags`, then
  `git checkout v<version>`) and run `docker compose pull && docker compose up -d` in
  `packaging/`: the image is no longer built. With catalog adapters, or to keep building
  from your checkout, run `./setup.sh --build` once instead, which adds
  `compose.build.yaml` to `COMPOSE_FILE` in `packaging/.env`; `setup.sh` stops and says so
  when `.env` names adapters without it. The image built before, `shijhon:local` (or
  `<name>:local`), can then be removed with `docker image rm`.

## 0.10.0

- Music apps get your library right after installing or starting Shijhon, with nobody
  signing in to the dashboard first. Before, every app's library lists answered "Sign in
  once…" until an administrator signed in to Collection, which after a takeover of a
  Navidrome a household already uses stopped everyone's apps. Shijhon now reads the library
  with its own Navidrome account when it starts, after Navidrome's first scan and after the
  library changes, and apps answer that the library is being prepared only while the very
  first read runs. What each account may see, and its own choice of music, are unchanged.
  Accounts that may also read Navidrome's other libraries get those the same way, limited
  to the libraries Navidrome lets them read. Music added to the folder reaches apps by
  itself, usually about a minute after Navidrome has scanned it, and **Refresh music**
  shows it at once without asking you to sign in again. When Shijhon's Navidrome account
  cannot read the library (a wrong password, or no longer an admin), the Collection page
  says so, and apps keep the music they had. Shijhon's log has a line for each read of the
  library, with its reason and how long it took.
- The Docker setup can put Shijhon in front of a Navidrome you already run, as the NixOS
  module does with `navidrome.manage = false`. `setup.sh` asks whether to set up a new
  Navidrome or use a running one; for a running one it asks for its address and an admin
  account, creates Shijhon's own account with it and starts Shijhon without the bundled
  Navidrome. The admin password is never stored. The deployment guide's section "In front
  of a Navidrome you already run" says what to change on your Navidrome (the address it
  trusts, the music folder they share) and replaces the steps that copied Navidrome's
  database into a new one.
- `setup.sh` picks a network range for the Docker containers that is free on your machine
  and saves it in `.env` as `SHIJHON_NETWORK`, instead of always using 172.30.99.0/24,
  which failed with "Pool overlaps" where that range was taken. If you changed the range in
  `compose.yaml` by hand, set `SHIJHON_NETWORK` in `.env` instead.
- Each Docker installation builds its own image, named after its Compose project, so a
  second installation on the same machine no longer replaces the image of the first. The
  default project keeps `shijhon:local`. Run a second installation's setup as
  `COMPOSE_PROJECT_NAME=name ./setup.sh`: the name is saved in its `.env`, so later Compose
  commands in its folder act on it.
- Diagnostics shows a play of a song's own file, for example an MP3 below your minimum
  quality that no add-on had, as played from its file, not as "No audio".
- Setup and documentation fixes: `setup.sh`'s last message names the account you just
  created, the adapter question gives an example, and the NixOS guide gives the right
  status command and port for a Navidrome you run yourself and says that `systemctl status`
  shows Shijhon active a little before it answers.

## 0.9.0

- ListenBrainz is a second source of similar songs and artists next to Last.fm, and it
  needs no setup. A radio from a song, an album or an artist that is only in the catalog
  now has songs for everyone, also for people who have not set up Last.fm: for them it is
  made of the songs and artists that ListenBrainz's listeners play together, and for
  those who have, of both lists in turn. A catalog artist's similar artists come from both
  as well. Discovery mixes choose from ListenBrainz's songs too, and a song both list
  comes first. Agents get `find_listened_together`, which lists the songs people listen to
  together with up to five songs. Only artists' and songs' names, and the MusicBrainz IDs
  ListenBrainz gives for them, are sent to ListenBrainz, never an account or anyone's
  listening. For people with Last.fm, a radio never waits for ListenBrainz: it is asked in
  the background, and its songs join that radio from the next time on. A song whose
  credit names featured artists, which ListenBrainz often knows only under another
  recording, is found through ListenBrainz's recording search. After a failure
  ListenBrainz is not asked for a minute. The new **ListenBrainz** page, or
  `[listenbrainz] enabled = false`, turns it off. An optional ListenBrainz user token, set
  there or in `[listenbrainz] token`, lets Shijhon also look songs up with ListenBrainz's
  looser metadata lookup.

- A song you start in an app that loads the next song at the same moment (a player with
  two audio elements does) no longer waits for the next song's audio first. Shijhon
  could not tell which of the two you play until the app reported it, a few seconds
  later, and when the next song's request reached it first, it held the song you chose
  back as a song fetched ahead, so it started up to a few seconds late. Both now start at
  once.
- A song an app loaded ahead, or paused, plays on and can be sought in after its link at
  the add-on expired. While the app stays connected, Shijhon now reads each song on to its
  end, also one the app only loaded ahead and reads nothing of for minutes, and feeds the
  app from the audio it holds. Seeks and an app reading on after a pause are served from
  that audio at once, without asking the add-on again. Before, such a seek needed a new
  link, and when the add-on gave none the app got an error and stopped. A play keeps its
  own file to the end: never the library's copy at the same offsets once the song was
  saved. An add-on that asks not to be used for downloads is still read only as the app
  reads.
- With **Keep streamed songs** (`keep_streamed_audio`) on, every song Shijhon reads in full
  this way goes into your library, also songs an app only loaded ahead.
- A new link to a song's file that the add-on gives no ETag for is used for a play only
  when its first bytes are the play's: another file of the same size is no longer played
  on from the middle.
- Each request's line in the log now also tells when Shijhon sent its answer's start and
  its first body bytes (`start sent …ms, first body sent …ms`) and, when it saw the app
  close the connection, when (`disconnect seen …ms`), next to how long the whole request
  took, which for a song is how long the app kept reading it. "Sent" means handed to the
  web server, not received by the app.
- The first song started after a change on the Add-ons page no longer holds up every
  other request for a moment: the add-ons' connections read the system's certificates
  once, not twice per add-on each time they are set up.

### Upgrading

- ListenBrainz is asked from the first start after the upgrade, for everyone: Shijhon then
  connects to labs.api.listenbrainz.org (and, with a token, api.listenbrainz.org). To keep
  it from doing so, set `[listenbrainz] enabled = false` before that start, or turn it off
  on the ListenBrainz page afterwards. There is no database migration.
- Radios saved before the upgrade get ListenBrainz's songs in the background the next
  time they are asked for.

## 0.8.1

- The background correction of joined artist credits ("A, B") now asks only the add-ons
  that are a catalog only, those listed apart on the Add-ons page. Before, it also searched
  add-ons that deliver audio, and their searches can reach a service that acts on them.
  Playlist imports and your own searches still ask every add-on with a catalog.

## 0.8.0

- Each person can follow their artists on the new **New releases** page: the artists they
  favorited, the artists of their favorite albums and songs, and the artists they played
  most. Their releases of the last 30 days that the library lacks come first among the
  newest albums in apps, and on that page. It is off until turned on, and nothing is added
  to the library until a release is played, favorited or added. Shijhon checks the
  followed artists once a day in the background, and apps' lists are answered from what
  that check saved. Catalog page > Advanced settings > New releases has its settings.
- Starting a radio from a song, an album or an artist that is only in the catalog now
  gives songs, for each person who has set up Last.fm on the Playlists page. The songs
  are what Last.fm lists as similar: those in your library are your own, the others are
  catalog songs. A catalog artist's page shows similar artists once their list is made,
  which happens in the background after the first view. Only an artist and a title are
  sent to Last.fm, with that person's Last.fm key. `[search] radio = false` turns this off.
- Shijhon can send notifications through Apprise to the addresses set on the new
  **Notifications** page or in `[notifications] urls`. It reports an add-on that needs
  sign-in, a blocked cleanup, a usage export that is out of date, a music import waiting
  for review, a playlist refresh that failed, and an upgrade of the database that went on
  without its snapshot. Each is sent once when its state begins
  and at most once an hour about the same thing, each kind can be switched off, and the
  page can send a test notification. An add-on's sign-in link is included only when it is
  a plain address.
- An administrator can set how many catalog releases each account may add to the library
  within 24 hours, on the Catalog page or with `[catalog] user_releases_per_day`. There is
  no limit by default, and administrators and albums completed by the fill policy are not
  counted. At the limit, apps are told that the daily limit of added releases is reached
  and nothing is added; a request that names several releases adds all of them or none.
  Playlists are published without the songs of the releases beyond the limit, in the
  playlist's order, and say how many were left out. A scheduled refresh the limit leaves
  nothing of is put off until the next one. The Collection page and connected agents show
  where an account stands.
- An agent can search the catalog and add albums to the account's library, or a limited
  number of an artist's releases, with a new permission for adding and a preview of what
  would be added. An administrator's agent can list the albums in the Library's review
  list, fill, keep or match each one again, and read a summary of the server's status,
  with a new server administration permission that works only while the account is a
  Navidrome administrator. The sign-in page shows both permissions cleared until they are
  selected. Agents can read an account's new releases with `get_new_releases`. Revoking
  an agent, or removing its connection, stops the work it had started.
- The Library page has a search that narrows its lists by title and artist. Several
  albums can be selected in a list, or all it holds under the search, and filled from
  their most likely release, kept as they are or matched again in one go, with progress
  on the page and a way to stop. The page lists the filled albums on request.
- A filled album can be filled from another release that fits it (**Wrong edition?** on
  the Library page), as long as nobody has used the songs the first fill added. A change
  that is interrupted is finished by Shijhon itself. Afterwards a favorite, rating, play
  or playlist entry for a song the new release lacks is answered as not found.
- The library pass reads the track lists of releases already in the library again, about
  once a month and once a week while a release is new. It adds tracks the catalog has
  added since and corrects the lengths of songs that have no audio yet. No song moves,
  changes its ID or is removed, and other differences are counted and left as they are.
  `[fill] refresh_track_lists` (on by default, under Advanced settings on the Library
  page) turns this off.
- `shijhon backup` writes a checked copy of Shijhon's database, with the configuration
  file and the service account's password file, into a folder of its own, also while
  Shijhon runs. It says what the backup holds and what it leaves out, such as Navidrome's
  database and the placeholder folder.
- For administrators, the dashboard's sidebar shows how many albums wait in the Library's
  review list and how many add-ons need their operator to sign in.
- The dashboard shows times in your browser's time zone. Without JavaScript they stay in
  the server's zone.
- The background correction of credits changes only the credits of a song as it is when
  written. Before, it could write back a title or a length that had changed while it
  looked the artists up.

### Upgrading

- Database schema 45, upgraded at startup. Before a start upgrades the database, Shijhon
  now writes a checked snapshot of it into `snapshots` in its state folder and keeps the
  newest one of the schema it upgrades from and of the highest other schema. Leave room
  there for a copy of the database plus 64 MB. If the snapshot cannot be written, Shijhon
  upgrades and starts without it, as earlier versions did, and says so in its log, to
  administrators on the dashboard until one dismisses it, and in a notification.
  `upgrade_snapshots = false` turns the snapshot off.
- Shijhon now depends on Apprise (2.1 or later). Packagers who build without `uv.lock`
  need to add it.
- Agents connected before keep their permissions. They gain the permissions for adding
  and for server administration only when connected again.

## 0.7.0

- An add-on can say that its operator must sign in again: HTTP 503 with
  `{"error": "needs_sign_in"}`, optionally with the `url` of its own page for it. The
  Add-ons page, the plan, Diagnostics and the log show "Needs sign-in" with a link to that
  page, instead of an add-on error. It counts toward no cooldown; plays and downloads pass
  the add-on over for 10 minutes at a time until it delivers audio again, and playlist
  preparations wait for it. **Check again** beside it says its operator signed in.
- Songs and albums credited to several artists ("A & B") now list each artist, so each
  gets their own page and picture; earlier placeholders are corrected in the background.
- Artists Navidrome finds no picture for get the catalog artist's picture, set in
  Navidrome (Catalog page > Advanced settings > Pictures for artists without one; on by
  default).
- Files that name several artists in one text ("A, B") get the list of those artists
  when a catalog lists them and their names are exactly that text, so each artist gets a
  page and a picture: imported files as they are published and placeholders the catalog
  could not split (Catalog page > Advanced settings > Each artist of a joined credit; on by
  default, off gives the files back), and the files in your music folder only with **Also
  fix files in your music folder** (off by default; the folder must be writable for
  Shijhon; NixOS: `libraryWritable`). The catalog, the catalogs of all add-ons that have
  one, and other installed catalog adapters named in `[catalog] artist_lists_catalogs`
  (Catalog page > Advanced settings > More catalogs for artist lists; none by default),
  such as `["musicbrainz"]`, are asked for those lists.
- An explicit track whose recording would take its artist over `max_per_artist` (a
  featured credit can resolve to the main artist's recording) is left out with the new
  reason `artist_limit`, and the other tracks are published. Before, the whole request
  failed. Adding tracks keeps a song the playlist repeats after an edit.
- A playlist import whose ISRC or duration cell cannot be read (`n/a`, `3m45s`, a date,
  an `EXTINF` length of `-2`) ignores that hint for the entry and imports the rest.
  Before, the whole file was refused. Several columns that could supply one hint, such
  as `Duration` and `Time`, are not read unless one is mapped.

### Upgrading

- Database schema 38, upgraded at startup.

## 0.6.1

- A seek or a resume after add-ons raced for a song stays on the add-on that played it.
  Before, it could get the file of an add-on that lost the race.

## 0.6.0

- The routing modes are replaced by a plan on the Add-ons page: a timeline of steps, with
  presets (Fastest, Fastest three, Main with backups, One at a time, Ready first).
- Add-ons in one step start together. The next step joins when the step's time has passed
  without audio, or at once when every add-on in it has failed; the add-ons already asked
  keep trying, and the first audio plays.
- In a play, an add-on's requests may take until apps stop waiting.
- An add-on that keeps timing out cools down, judged against its usual speed (**Slow
  after**), and one that lacked a song is not asked for it again for a day.
- An add-on's own time is now its **Time for a download**, used when nobody is waiting:
  downloads, warm-ahead and apps' fetches ahead, one add-on at a time.
- Diagnostics lists the latest song starts: every add-on asked, when it joined, what it
  answered and how long it took.
- On a phone the plan is folded at first, under a button that shows it.

### Upgrading

- Database schema 35, upgraded at startup. Each add-on gets its own step in the list's
  order, keeping its time as both its step's time and its time for a download.
- A routing mode saved on the dashboard becomes its plan. One in the configuration file is
  ignored: replace Primary first with `ready_checks = true`, `ready_handover_seconds` set to
  the primary's time and its add-on first in the list.
- For add-ons in the configuration file, `budget_seconds` is now the time for a download and
  `step_seconds` the step's time, applied at every start: set `step_seconds` to keep a step's
  time. `with_previous` puts an add-on in the step of the one before it.
- Removed: `routing`, `primary_source`, `reliable_source`, `primary_budget_seconds`,
  `reliable_lookup_after_seconds`, `max_attempts`, `primary_cooldown_switches`,
  `primary_release_miss_minutes`.
- Renamed, with saved values kept: `primary_cooldown_timeouts` is `cooldown_timeouts`,
  `primary_miss_hours` is `miss_hours`.
- New: `ready_checks`, `ready_handover_seconds`, `slow_after` (also per add-on).

## 0.5.1

- Album pages, artist pages and searches take less work per request, so an app opening many
  at once waits less. A request asks Navidrome for an account's library access once, and
  requests at the same moment share the question. Access changes still count at once.
- A search reads fewer rows from Navidrome when the first ones hold what was asked for.
- The answer to an agent's change waits a few seconds for the result and says what to call
  next. It no longer shows the old songs as if they were the result.
- An error about too many tracks by one artist names the artists and how to allow more.
- `import_playlist` says that matching runs in the background and when its review key is
  ready.
- A live playlist reads as published after a preview of a change to it is discarded.
- Discarding a preview of added tracks gives the playlist back the tracks it had. They used
  to come back with the next addition.

## 0.5.0

- Library lists and searches stay fast as a library grows, and one app's large request no
  longer holds up the others. The artist list, album pages and searches of a library of
  12,000 songs answer in a fraction of a second instead of tens of seconds, and they no
  longer fail with "the view is being prepared" while another list is read.
- After a change to the library a list answers as it stands if its refresh takes more than
  3 seconds, with the new songs following once the refresh is done, instead of failing. A
  removed song disappears at once.
- A list that takes 3 seconds or more to read is read again from Navidrome less often than
  every minute, in proportion to how long it takes, unless the library changed.
- A refresh of the library index compares it without holding up anything else and writes
  only the songs that changed. Reported plays, playlists, the Collection page and an import's
  review do less work on a large library.
- Database schema 33: new counters and an index. It upgrades on its own at startup.
- New agent tools replace a playlist's songs under the same playlist ID, remove and
  reorder songs, publish or discard previews, create and manage discovery mixes, and
  import a pasted list with match review. Agents can list all of an account's Shijhon
  playlists; reading their songs needs the matching permission.
- **Playlists** starts with AI agents: the MCP address and the connected agents.
  Administrators set the agent address under **Server → Agent access**, and can allow
  plain HTTP on a home network. `setup.sh` asks for the address.
- Administrators can allow server AI on the machine or its network from the dashboard. In
  the Compose setup, `host.docker.internal` reaches the machine Shijhon runs on.
- **Server AI** on **Playlists** is one section, with one form for the connection.
- Use optional ISRCs and durations from playlist exports to distinguish recordings
  during import, and show the supplied hints in the review.
- The NixOS service sets up Navidrome from the system's Nixpkgs and creates Shijhon's
  service account and the configured account at the first start. Navidrome listens on a Unix socket only Shijhon can open, and counts each app apart for
  its login limits.
- The NixOS options changed: `configDirectory` is gone (use `settings` and
  `environmentFile`), `usageDirectory` is now `usageExport.directory`, and `port` is
  4533 by default (was 8765). A self-managed Navidrome needs
  `navidrome.manage = false`. The guide has the steps from the earlier service.
- On NixOS, a Navidrome that already has accounts gets Shijhon's service account through
  an admin account (`account`). The service can take over an existing `services.navidrome`
  with its data, and a self-managed Navidrome no longer needs the service account made by
  hand.
- Fixed on NixOS: a Navidrome running as another user could not read the files Shijhon
  wrote into the placeholder folder.
- The NixOS service stops at build time with a Navidrome version Shijhon is not tested
  with; `navidrome.allowUntestedVersion` tries it anyway, with a warning.
- Local AI runners for playlists can run inside the NixOS service's sandbox
  (`aiRunner`).
- `[navidrome] socket` connects Shijhon to Navidrome through a Unix socket.
- A shorter NixOS guide, with a reference page for the options and less common setups.

## 0.4.0

- Rename add-ons under their **Settings** on the **Add-ons** page. Only the name changes:
  the add-on keeps its catalog and songs, and the settings that name it follow.
- List add-ons that provide only a catalog in their own **Catalog only** section, without
  the settings that only matter for audio. Playback's primary add-on and preferred
  fallback offer only add-ons that supply audio.
- Ask add-ons for audio only when their manifest lists `stream`.
- Treat a `503` with `Retry-After` at `/stream` as "still preparing": Shijhon asks again
  within the add-on's time instead of counting an error.
- Count request limits per add-on rather than per address, by default 5 a second after
  10 at once; a 429 pauses only the add-on that sent it.
- Agent-curated playlists publish the tracks that resolve instead of failing on one
  that does not, and the request's status reports every track: what it became, or why
  it was left out, with the nearest songs found. `require_all` keeps all-or-nothing.
- When several versions of a requested track match, an agent-curated playlist takes the
  original release instead of failing.
- Add tracks to a published agent-curated playlist, in the places of left-out tracks or
  at its end, with `add_playlist_tracks` (or `POST /requests/{id}/tracks`).
- A playlist change sent while another playlist is being published answers at once
  that nothing was changed and to send it again, instead of timing out without saying
  so. Status and capabilities answer during a publication.
- Upgrading migrates the database to schema 32: take a backup first
  ([upgrades](docs/deployment.md#upgrades)).

## 0.3.0

- Use an add-on as your catalog with complete album details (disc and track numbers,
  release kinds, song and ISRC lookups and complete discographies) through an optional
  [extension of the add-on protocol](docs/reference/add-on-protocol.md#the-full-catalog-extension).
  Confirm its catalog identity on the **Catalog** page ([catalogs](docs/catalogs.md)).
- Use Mornye extensions as add-ons, including as your catalog, with the separate
  [Shijhon Mornye extension bridge](https://github.com/Jasshl/shijhon-mornye-bridge). It
  is not affiliated with Mornye.
- **Discard** on a music import now deletes the uploaded files that were not added to
  the library and frees their space; files skipped or left out of a finished import are
  deleted too. Imports stay tied to their library when import limits or paths change.
- Show stars and ratings in apps' lists at once, and keep lists fast while you play
  music.
- Keep agent connections working when an agent retries a token refresh within
  20 seconds.
- Rename the Playlists page's **Disconnect** to **Forget my playlist settings and
  history**.
- Fix issues from a review of the whole project, among them: an add-on's own headers no
  longer follow redirects to other servers; agent connections limited to fewer
  permissions cannot read private playlists; errors no longer show server paths;
  library writes never replace a file already there; clean and explicit versions stay
  apart; names such as "Feathers" are no longer split as a featured artist; a missing
  or unreadable `--config` file is refused instead of starting empty.
- Upgrading migrates the database to schema 31: take a backup first
  ([upgrades](docs/deployment.md#upgrades)).

## 0.2.1

- Speed up music uploads and library updates for large import batches.
- Make interrupted uploads easier to resume without uploading completed files again.
- Let imports request a fresh sign-in without logging out or losing uploaded files.
- Show upload progress across the whole batch, including files currently transferring,
  and update received-file counts and file-page ranges as uploads advance.

## 0.2.0

- Make playlists on the new **Playlists** page and publish them to Navidrome: discovery
  mixes from your Last.fm listening history (AI curation optional), playlists you
  describe in your own words (an AI connection is needed) and imports of existing
  playlists. Mixes and described playlists can refresh regularly
  ([guide](docs/playlists.md)).
- Import a playlist from pasted lines or a file (M3U, PLS, XSPF, JSPF, ASX/WPL, CSV/TSV,
  text). Its songs are looked up in your library, the catalog and the catalogs of enabled
  add-ons; the review shows what is missing. **Recheck** looks for missing songs again
  and, once you confirm, adds them to the same playlist, keeping your own edits
  ([guide](docs/playlist-imports.md)).
- Refreshed playlists learn from your edits in Navidrome: songs you remove stay out of
  later refreshes. The playlist's page shows what it learned and can forget it.
- Base a described playlist on playlists or songs you have ("like my Evening mix, but more
  energetic"). Connect AudioMuse-AI (optional) to give it facts about how songs sound; its
  Navidrome account can be limited to songs with real audio
  ([guide](docs/sound-analysis.md)).
- Connect agents through OAuth and MCP to request playlists, read song facts and prepare a
  playlist's audio; an optional skill is included ([agent setup](docs/agent-access.md)).
- Choose what your apps show on the new **Collection** page: **All**, the default, holds
  everything you collected; **Original imported library** your imported music, the
  albums of playlists you imported and your favorites; **Shijhon library** the catalog
  albums Shijhon added because you played, saved, favorited or listed them; or a library
  you make by hand. Albums are always complete, and each account has its own
  ([guide](docs/collection.md)).
- Import music files from the browser: upload, review, then approve. Songs the library
  already has are linked instead of added again, an album below your minimum quality can
  be added from the catalog instead, and other files go into the library with their tags
  as they are. An imported file can also give its audio to the matching song Shijhon added
  from the catalog ([guide](docs/music-imports.md)).
- Choose a minimum audio quality on your **Audio quality** page. For a song whose file is
  below it, Shijhon tries the add-ons first, passing over audio known to be below your
  minimum; otherwise the file plays. After you play one of your own imported songs this
  way, better audio from the add-ons replaces its file (on by default; switch it off on
  the same page) ([guide](docs/configuration.md#audio-quality)).
- Turn on **Keep streamed songs** on the Cleanup page to keep a song Shijhon received in
  full while an app streamed it in place of its silent placeholder, as a downloaded song
  is kept.
- Prepare a playlist's audio on the new **Downloads** page, with progress, cancel and
  retry; then use your app's download action to save it on the device. Downloads are
  spread across your add-ons, with limits on simultaneous downloads and an optional
  hourly quota.
- When a catalog release is the same album as one you own, using it adds the songs your
  album lacks into that album, keeping your files and song IDs, instead of a second album
  beside it. When your album cannot safely take them, nothing is added and the album waits
  for review in Library; albums without a match get a **Match again** action.
- Songs saved from add-ons as fragmented MP4 or Ogg FLAC no longer show as 0:00 in apps:
  they go into the library in a form whose length Navidrome reads, without re-encoding,
  and songs saved before are corrected in the background.
- A redesigned dashboard: pages grouped in a sidebar, shorter text with details on demand
  and a save bar on settings pages. Drag add-ons into order, or switch them all on or off.
- Run Shijhon as a NixOS service from the included Nix flake ([guide](docs/nixos.md)).
- Changed defaults: for compressed files below 192 kbit/s, and any file below 44.1 kHz,
  the add-ons are tried first (see the minimum quality above); set `[delivery]
  quality_default = "any"` to play every file as before. Four whole-song downloads per user
  at once (was two) and no hourly download quota (was 120); set `[delivery]
  user_downloads` and `user_downloads_per_hour` to keep the old limits.

- Shijhon now chooses an edition automatically when several fit an album you partly own.
  Automatic and manual matching can handle different track numbers.
- Review or change automatic choices on the Library page before missing tracks are added.
- Unmatched albums and those marked "Keep as is" show playable catalog editions beside them.
- The Playback page hides empty add-on defaults.

Before upgrading, stop Shijhon and back up its state, Navidrome's database and the library.
The first start upgrades Shijhon's database to schema 24 and signs dashboard sessions out.
Then sign in once to **Collection** on the dashboard and wait until your music shows: until
then, music apps get an error asking for this. Catalog albums that 0.1.0b1 added are in no
library until you add them on the Collection page (**Show → Everything on the server**).
An older version cannot open the new database: going back means restoring that backup
([upgrades](docs/deployment.md#upgrades)).

## 0.1.0b1

The first public beta.

# Privacy and security

## Logins

Navidrome checks every login. Before Shijhon handles a catalog or audio request, Navidrome
must accept the caller's credentials (for a share link, the link itself). Shijhon has no
user accounts of its own.

An accepted login is reused for a minute (`[server] credential_cache_seconds`), so a
password changed or a user removed in Navidrome is still accepted for that long. Shijhon
checks a login with a GET request, which means credentials an app sent in a POST form
travel in a query string, between Shijhon and Navidrome only.

## The dashboard

- Sign in with your Navidrome account. Personal pages check with Navidrome that the
  account, by its user ID, still exists and can use the configured music library, and
  installation pages also check that it is an administrator now. When Navidrome cannot
  confirm this, the page refuses; an account that was an administrator earlier gets no
  grace period. A sign-in lasts 7 days, or 12 hours without use. After you change your
  Navidrome password, your next sign-in here ends your other dashboard sessions (see
  below). Sign-in attempts are limited to 5 a minute per address (for IPv6, per /64).
- Playlists and Downloads act as you with the salted token Navidrome gives at your
  latest sign-in to the dashboard or of a connected agent (Navidrome's own token and salt,
  never your password), so neither page asks for your password. Shijhon saves it in its
  private database with that sign-in's token epoch (described below), and Navidrome checks
  it each time it is used. Downloads keep a copy of it. On the dashboard only a form saves
  that copy: **Prepare audio** at the first use, **Connect downloads**, or **Prepare
  audio**, **Resume** or **Retry** after Navidrome refused the copy or your password
  changed. While songs are being prepared, such a form keeps a copy Navidrome still
  accepts. Opening a page saves nothing. A connected agent with the Downloads permission
  saves the copy when it prepares, resumes or retries audio preparation, and then takes up
  the latest saved sign-in whenever it is another token than the copy, which pauses
  unfinished preparation until **Resume**.
- After a password change Navidrome refuses the old token, and the pages ask you to sign
  in again. Navidrome gives the same answer while its limit on failed logins holds, so the
  pages say to try again in a minute, or to sign in again if you changed your password,
  however often Navidrome repeats it. That limit counts the failed logins of your username
  from Shijhon's address (5 within 20 seconds by default), so checks of an old token can
  make Navidrome refuse your new one for a short while. It does not stop a sign-in to the
  dashboard or while connecting an agent, which goes to Navidrome's own sign-in and is
  saved on that check. To spend as few failed logins as possible, Shijhon sends the checks
  of one token to Navidrome one at a time, so that after a password change the first
  refusal stops the others, however recently Navidrome accepted the token. It does not
  offer a token Navidrome refused again for a minute, so each token costs at most one
  failed login a minute. It keeps two tokens of an account, the saved sign-in and the
  Downloads copy, and work under way may still use the token it began with. It takes up a
  sign-in known to be from after a password change without offering the older copy first,
  also for a song whose preparation has already begun. When Navidrome doesn't answer a
  check, the checks waiting with the same token get that answer for a few seconds instead
  of each asking, and no check waits more than half a minute for its turn or a minute for
  Navidrome's answer. Shijhon keeps these pauses in memory only, so a restart forgets them.
- Navidrome raises a number for each account, its token epoch, whenever the account's
  password is set, also when an administrator enters the same password again, and
  includes it in its answer to a sign-in. When a sign-in here, on the dashboard or while
  connecting an agent, shows a higher epoch than the account's previous one, Shijhon ends
  all the account's other dashboard sessions in the same step that saves the new sign-in.
  A browser you no longer trust therefore never uses the new password's sign-in. A
  request it sent just before that step takes up nothing of the new sign-in and is sent to
  sign in, and a sign-in it made with the old password just before the change, if
  Navidrome accepted it before the change, makes no session and saves nothing. Until that
  next sign-in, older sessions stay signed in, although Navidrome refuses their saved
  sign-in. A sign-in with the same password keeps your other sessions. The comparison
  needs an earlier sign-in's epoch, so an account's first sign-in after Shijhon began
  recording them ends no sessions, and sessions from before stay until a later password
  change shows. With a Navidrome version that reports no epoch, a password change ends no
  sessions. Connected agents keep their access after a password change; revoke them on
  **Playlists**.
- A sign-in whose epoch is lower than the account's previous one is from before a
  password change that a later sign-in already showed, or Navidrome was restored from a
  backup. Shijhon asks Navidrome whether it still accepts the session token of that
  sign-in, which Navidrome does only while the token's epoch is the account's current
  one. If it does, Navidrome was restored: the lower epoch is kept for the next
  comparison, and no session ends. If it doesn't, the sign-in makes no session and saves
  nothing, and the page asks you to sign in again with your current password. A restore
  can also bring Navidrome back to the epoch Shijhon recorded last, undoing a password
  change that no sign-in here had shown yet. The next sign-in then looks like one with the
  same password and ends no sessions.
- **Forget my playlist settings and history** deletes the saved sign-in and the Downloads
  copy and disconnects Downloads, also if they were never used or Shijhon had no saved
  sign-in for the account. **Disconnect downloads** is offered while Downloads hold a copy,
  also one Navidrome refuses. It deletes only that copy, and only **Connect downloads**
  connects them again. While songs are being prepared it is refused, and the page says to
  cancel preparation and wait for the current songs first. It never waits for Navidrome.
  While Navidrome can't confirm your account, the Downloads page says so and offers only
  the disconnect, which works with your signed-in session alone. Signing out ends that
  browser's session and deletes neither, and revoking an agent ends only that agent's
  access.
- Two things still ask you to sign in: the music-import page, after an hour without use
  or a server restart, because it needs the temporary bearer described below, and
  connecting an agent, which has its own sign-in page.
- Navidrome's Last.fm key, when you choose it, is read with Shijhon's service account,
  because it is Navidrome's own setting and the same for every account. Only the key is
  kept from Navidrome's answer. While Navidrome can't give it, a new Last.fm username or a
  switch to Navidrome's key is not saved, and other saves keep the key saved from
  Navidrome. A key never moves from one source to the other: a switch to your own API key
  keeps only a key you enter with it.
- Apps' library reads use Shijhon's own service account. Reads made as your own account,
  such as reading your favorites into your libraries, and the music-import page use a
  temporary Navidrome bearer from your sign-in to the dashboard or Navidrome's web
  interface. It is held only in memory and checked fresh with Navidrome. After an hour
  without a successful check, or a server restart, the import page asks you to sign in
  again, and your favorites are read again once you have. The dashboard session and saved
  library choices stay.
- The dashboard shares its origin with Navidrome's web interface. Its own cookie, CSRF
  tokens and a strict content security policy protect it, but a script running in
  Navidrome's web interface could still use a signed-in admin's session. Keep Navidrome up
  to date; `[server] dashboard = false` turns the dashboard off.

## Network

Remote [agent access](agent-access.md) uses OAuth with S256 PKCE, short-lived access
tokens and rotating refresh tokens. An agent gets only the
[permissions](agent-access.md#permissions) chosen at sign-in, and reading personal data
needs its own permissions. Navidrome is asked fresh whether the account and its library
access are still current, and personal work stays tied to the account it belongs to.
Configuring the shared AI service and approving its models need a current administrator,
whatever was granted; with the `settings` permission, an agent can only choose among the
approved models for its own account. An agent's `admin` permission reaches the Library
page's albums and a read-only status summary, and only while its account is a Navidrome
administrator, which is asked of Navidrome at every call. Hashes of credentials and codes,
and the Navidrome authorization agents act with, are kept in Shijhon's private database.
Signing an agent in does not hand its model subscription to Shijhon.

- Keep Navidrome private, reachable only through Shijhon.
- The connection is not encrypted as the Compose file sets Shijhon up, so it is for a
  network you trust. For access from outside, put a TLS reverse proxy in front
  ([deployment.md](deployment.md#network-and-reverse-proxy)), and keep query strings out of
  its access log, because apps send credentials there.
- Add-ons reach public addresses only, and so do their audio links and every redirect:
  each connection's addresses are checked before connecting. `reach = "loopback"` or
  `"private"` is broad, since such an add-on may lead Shijhon to any address in that
  range. Link-local addresses (such as cloud metadata services) are never allowed.
- A catalog adapter gets an HTTP client that reaches public addresses only.
- AudioMuse-AI, when set up ([sound analysis](sound-analysis.md)), is reached at the
  address you set and nowhere else, and no redirect is followed. Its token is sent only to
  the host it was set up with: when the address moves to another host, by whatever means,
  the token is not used until it is entered again. `reach` works as for add-ons, so use
  `"loopback"` or `"private"` only for a service you run.
- Notifications, when an address is set ([configuration](configuration.md#notifications)),
  go only to the Apprise addresses you give. The add-ons' address checks do not apply to
  them, because they are your own choice and may be a service on this machine or your home
  network; Apprise's services make their own connections (HTTP, email, MQTT and others).
  Anyone who can sign in to the dashboard as an administrator can set them.
- Last.fm is asked for similar songs and artists when a person who set up Last.fm on the
  Playlists page starts a radio from a song, an album or an artist, or opens an artist's
  page, in their library or in the catalog
  ([how it works](how-it-works.md#radio-and-similar-artists)). A request holds an artist's
  name, or an artist's name and a song's title, and that person's Last.fm API key. It
  holds no Last.fm username and nothing about what anyone listened to. The lists made from
  the answers are saved without the person's name and are used for everyone who has set
  up Last.fm. `[search] radio = false` turns these requests off.
- ListenBrainz is asked for songs and artists listened together, by default and for
  everyone, without any setup: for a radio from a song, an album or an artist, for an
  artist's similar artists (in the library or in the catalog), for discovery mixes'
  candidates and for agents' `find_listened_together`
  ([how it works](how-it-works.md#radio-and-similar-artists)). Shijhon asks
  labs.api.listenbrainz.org, and with a token also api.listenbrainz.org. A request holds
  artists' names and songs' titles, or the MusicBrainz IDs ListenBrainz gave for them, and
  nothing else: no account, no username, nothing about what anyone listened to, and no
  token except the optional installation-wide one, which goes only to
  api.listenbrainz.org. Discovery mixes send the artists and titles of the most played
  songs of a person's imported history as such names, without saying whose they are.
  Shijhon names itself and its version in each request. The answers are kept in memory for
  a day, and the radio lists made from them are saved like the others, without a person's
  name. The ListenBrainz page, or `[listenbrainz] enabled = false`, turns these requests
  off, and `[search] radio = false` turns off those of radio.
- Catalog covers are served as publicly cacheable (`Cache-Control: public`, a day).

## Logs

Logs leave out query strings and credentials, and cut any address down to its host
(add-ons appear under the names you give them). Searches are logged without their text,
and requests for similar songs and artists, and ListenBrainz's lookups, without the names
they are about. Playback lines name the song, the add-on and the timings, so the log shows
what was played and when. Dashboard sign-ins and changes log the verified user's name.
Failed logins omit the submitted name, because a password may have been typed there.

## What notifications say

A notification names the state and what it is about: the add-on by the name you gave it,
with the link to its sign-in page when the add-on gave one and it is a plain address. A
link with a query string, a fragment, or a user name or password could hold a credential,
so it is left out and the notification says the link is on the Add-ons page, which shows
it. One about someone's music import or playlist refresh names their account and nothing
of the music: no titles, artists or playlist names. That is more than the dashboard
shows an administrator about playlists, which lists only their own; other accounts'
imports are listed on **Manage all imports**. One about a
database upgrade that went on without its snapshot names the schemas and why in general
words, such as how much space the snapshot needed, and no path. Apart from such a plain
sign-in link, a notification never holds an address, a token or a credential, and the services it passes through see what it
says. Apprise's own log, which can print an address with its token, is never written.

## What Shijhon stores

Shijhon's database is in `state_dir`, readable by its owner only. About the library and
the catalog, it holds:

- the placeholders, the catalog releases they came from, which Navidrome songs they became
  and when each was last served;
- album matches, saved artist discographies and the lists radios and similar artists are
  made of;
- records of releases the cleanup took out, and the catalog releases agents were asked to
  add to their accounts' libraries, with each one's outcome;
- sound facts read from AudioMuse-AI, if used: per song ID, its tempo, key, energy, six
  scores and style labels;
- Last.fm tags of songs (by artist and title), fetched again after 30 days.

About the installation, it holds the add-ons' URLs and settings, which can hold keys; the
settings saved on the dashboard, secrets included, with who saved them and when; and the
shared AI configuration, stored separately from personal profiles. It also holds the
states notifications report, by add-on, import or playlist ID, with when each began and
when one was last sent. When an upgrade went on without its snapshot, it keeps from which
schema to which, when, and why (a kind such as not enough free space, with the sizes or
the system's error number), until an administrator dismisses it on the dashboard.

About people, it holds:

- dashboard sessions (a hash of the cookie, the immutable user ID and the canonical name);
- the salted token and salt Navidrome gave at the account's latest dashboard or agent
  sign-in, with that sign-in's token epoch, never the password, for Playlists, and a copy
  for Downloads. Forgetting the playlist settings deletes both, and disconnecting
  downloads deletes the copy;
- the token epoch of the account's latest sign-in, a number kept by the account's ID, to
  tell which sessions are from before a password change. It outlasts forgetting the
  playlist settings and the account's deletion in Navidrome, and `shijhon saved` neither
  shows nor clears it;
- connected agents' OAuth clients, grants and tokens;
- personal playlist connections, imported history, requests and preparation jobs, and the
  edits learned from refreshed playlists;
- music import jobs and their file lists;
- for accounts that turned new releases on, the artists they follow and the releases found
  for them, removed when they turn it off;
- while a daily cap on adding is set, which account (its user ID) added which catalog
  release and when, for accounts the cap limits. These records are kept for 24 hours;
  older ones are removed when the next addition is counted and at each start.

For each account, the collection also keeps its library profiles and a durable record of
the catalog and shared music it added: when it was first added, the recording's details,
and whether it came from the account's activity (a play, favorite, rating, playlist,
download, share or bookmark in an app, a playlist Shijhon published for it, audio it
prepared) or from a choice on the Collection page. It keeps the account's favorites as
last read from Navidrome and the songs of the playlists it imported, for its Original
imported library, and the songs and albums of accepted actions until they are recorded.
From the upgrade to schema 24 it also keeps, once, the catalog albums carried over and,
once given, the account they were given to (its user ID, its user name then and when).
Disabling songs or archiving a profile does not erase these choices. This is one record
per song, not a log of plays. The shared music pool reuses files and catalog data across
authorized accounts, while each account's collection records stay bound to it.

Beside the database, `state_dir` holds a cache of catalog covers (up to 1 GB by default),
songs from DASH links (up to 1 GB, emptied at every start) and downloads under way. It
also holds snapshots of the database taken before upgrades (the newest of the schema last
upgraded from and of the highest other schema). These hold what the database holds,
secrets included, and are readable by their owner only.

Backup sets are made by the backup job, a process of its own, and kept where only it can
read them: they hold Shijhon's database and a copy of Navidrome's database, with Navidrome's
secrets and its users' encrypted passwords, and Shijhon's configuration file (never the
service account's password file). Shijhon's own process never reads them or Navidrome's
database: it only pauses its library writes for the job and keeps the job's outcome
(whether it worked, when, the set's name, size and checksum)
([in detail](reference/advanced-deployment.md#backups-in-detail)).

In your library, the placeholder folder holds the silent files, with a cover for
catalog-only albums, and audio downloaded for a download or a conversion, for a while.
For share links it also holds copies of your own files where a placeholder stands for a
recording you already have. Shijhon writes nowhere else in your library, except the
imports folder when [music imports](music-imports.md) are on, which holds the files people
upload, and the artist lists of files in your music folder when **Also fix files in your
music folder** is on ([how it works](how-it-works.md#each-artist-of-a-joined-credit); off
by default). Optional playlist discovery imports a personal history profile; playback scrobbles
remain authoritative in Navidrome.

## What the cleanup reads

The usage export is a filtered copy of Navidrome's database, made alongside Shijhon by a
process with no network access. It holds favorites, ratings and plays by item, playlist
entries, bookmarks, play queues, what is shared, each song's ID and path, and each album's
ID, name and artist. It holds no users, no user IDs, no secrets, no share links' keys and
no playlist names. Reading Navidrome's database directly instead
([advanced deployment](reference/advanced-deployment.md#reading-navidromes-database-directly))
gives Shijhon's container Navidrome's users, password data and secrets.

## What a signed-in user can learn about another

- Accounts with access to the same native library can browse its files and placeholders
  through **Show → Everything on the server**, whoever added them. Their active app
  libraries, custom profiles and personal addition records are separate. Shared music is
  not private file storage.
- A `download` of a playlist is inspected with Shijhon's service account, which sees every
  user's playlists. Whether the request is refused tells the caller whether another user's
  playlist of that ID holds catalog tracks.

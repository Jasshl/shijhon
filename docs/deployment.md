# Deployment

Shijhon runs in front of a stock Navidrome that only Shijhon reaches. For a new
installation, follow the [quick start](quick-start.md), which uses the Compose file and the
example configuration in [`packaging/`](../packaging). To put Shijhon in front of a
Navidrome you already run, read
[the next section](#in-front-of-a-navidrome-you-already-run). The rarer setups are in
[advanced deployment](reference/advanced-deployment.md).

On NixOS, use the [NixOS service](nixos.md) instead. It sets up Navidrome and Shijhon
together, also with a Navidrome you already run. Catalog adapters and moving from the
Docker setup are in [its reference](reference/nixos.md).

## In front of a Navidrome you already run

Shijhon can go in front of the Navidrome you run now, which keeps running as it is, with
its accounts, IDs, playlists, favorites and play counts. Nothing is copied: Shijhon reaches
your Navidrome over the network, Compose starts no Navidrome of its own, and you change two
settings of yours.

This needs Docker Compose 2.24.4 or newer (`docker compose version`). Run `./setup.sh` in
the checkout and answer `running` to its first question. It then asks for the music folder
your Navidrome scans, your Navidrome's address, an admin account of yours, your Navidrome's
data for the usage export, and the port your apps connect to. The admin account is used
once, to create Shijhon's own admin account, `shijhon`, and its password is not saved.

The script also makes a Docker network for Shijhon and your Navidrome. It is named
`shijhon-navidrome`, or `<name>-navidrome` with another `COMPOSE_PROJECT_NAME`. Its range
is one that nothing on the machine uses (`SHIJHON_NETWORK` in `packaging/.env`), and
Shijhon's address on it always ends in `.10`, for example `172.30.99.10`. Once Shijhon's
image is there, the script prints the changes your Navidrome needs, with the network's name and
Shijhon's address. At a terminal it waits until you press Enter once your Navidrome has
joined; without one it stops there, and the next run goes on. If Shijhon still can't reach
your Navidrome, the script says so and offers to try again.

The script writes `COMPOSE_FILE=compose.yaml:compose.existing-navidrome.yaml` into
`packaging/.env`, so later Compose commands in `packaging/` use both files. The
[second file](../packaging/compose.existing-navidrome.yaml) leaves out the Compose file's
Navidrome and uses that network.

### Your music folder

Give the folder your Navidrome scans, as this machine has it: for a Navidrome in a
container, the folder on the host that is mounted as its music folder, not a folder above
or inside it. Shijhon creates its placeholder folder, `_shijhon`, in that folder, so
Navidrome finds the files Shijhon writes inside its own library, at the path it has for
it. Navidrome can keep the folder mounted read-only. Shijhon's container runs as `PUID:PGID`
from `packaging/.env`, your user, which has to be able to read the music and write
`_shijhon`.

If your Navidrome has more than one library, Shijhon adds music to the first one, and each
account keeps access to the other libraries it may read. For another, set
`library_id` under `[navidrome]` in `packaging/config/shijhon.toml` to its ID
(`getMusicFolders` lists them) and restart Shijhon.

### Your Navidrome trusts Shijhon

Navidrome limits failed logins per app address, and it learns each app's address from
Shijhon only when it trusts the address it sees Shijhon at. That is its
`ExtAuth.TrustedSources` (`ND_EXTAUTH_TRUSTEDSOURCES` in its environment). Without it, all
apps count as one, and a device with an old password locks that person out on every other
device for a while ([client addresses](reference/advanced-deployment.md#client-addresses)).
Trust only Shijhon's address, written as a network (`/32`) without spaces, and make sure
apps can no longer reach Navidrome directly. Which address that is depends on where your
Navidrome runs.

**A Navidrome in a container on this machine**, in a Compose project of its own or started
with `docker run`, joins Shijhon's network. There it sees Shijhon at Shijhon's own address,
and Shijhon reaches it by its service or container name, for example
`http://navidrome:4533`. In your Navidrome's Compose file, with the range and the network
name the script printed in place of `172.30.99` and `shijhon-navidrome`:

```yaml
services:
  navidrome:
    environment:
      ND_EXTAUTH_TRUSTEDSOURCES: 172.30.99.10/32
    networks: [default, shijhon]
    # Remove its "ports:" once your apps use Shijhon.
networks:
  shijhon:
    name: shijhon-navidrome
    external: true
```

Then run `docker compose up -d` in your Navidrome's folder. A container started with
`docker run` joins with `docker network connect <name>-navidrome <its name>`, which lasts
until the container is created again, and gets the setting with
`-e ND_EXTAUTH_TRUSTEDSOURCES=172.30.99.10/32` when you create it.

**A Navidrome on this machine outside Docker** is reached at
`http://host.docker.internal:4533` (with its port). On Linux, which has not been tried yet,
that name is the address of Docker's bridge, usually `172.17.0.1`. Navidrome then listens
on every address (`ND_ADDRESS=0.0.0.0`), with a firewall that keeps its port from the
network but lets Shijhon's range in, for example with ufw
`sudo ufw allow from 172.30.99.0/24 to any port 4533 proto tcp`. It sees Shijhon at
Shijhon's own address, `172.30.99.10/32` in the example. With Docker Desktop on a Mac,
Navidrome can keep listening on `127.0.0.1`, and it sees Shijhon at `127.0.0.1`.
Trusting `127.0.0.1/32` trusts every program on that computer, which can then sign in to
Navidrome as anyone, so only do that where you trust them all.

**A Navidrome on another machine** is reached at its address, for example
`http://192.168.1.20:4533`. It sees Shijhon at this machine's address on your network, which
is the one to trust; let only this machine reach Navidrome's port, with a firewall on
Navidrome's machine. Shijhon also needs the same music files: share Navidrome's music folder
with this machine (over NFS or SMB, for example), give the shared folder as the music folder,
and let your user write `_shijhon` in it. Leave out the usage export, because a database
shouldn't be read over a network share.

If your Navidrome signs people in through a reverse proxy's header (`ExtAuth.UserHeader`
or `ReverseProxyUserHeader`), see
[sign-in by the reverse proxy](reference/advanced-deployment.md#sign-in-by-the-reverse-proxy).
Your Navidrome must also meet [what Shijhon needs](#what-shijhon-needs-from-navidrome).

### Moving your apps

Your apps then connect to Shijhon, at the port you gave, with the same accounts. Add
Shijhon as a **Subsonic** server ([connecting](quick-start.md#connecting)). Remove your
Navidrome's published port, so that nothing reaches it except through Shijhon: apps that
still connect to it directly would see Shijhon's placeholders there as silent songs. To give
Shijhon the port your apps used, set `SHIJHON_PORT` in `packaging/.env` to it once
Navidrome no longer uses it, and run `docker compose up -d` in `packaging/`. A reverse
proxy that sent people to Navidrome now sends them to Shijhon instead
([network and reverse proxy](#network-and-reverse-proxy)).

### Taking Shijhon out again

Stop Shijhon with `docker compose down` in `packaging/`. Your Navidrome still lists the
songs Shijhon wrote into `_shijhon`. Most are silent placeholders, but the folder also
holds audio Shijhon saved (downloads, kept streams) and the audio of catalog songs that
music imports gave real files to. Back up Navidrome's database and copy out any audio you
want to keep into a folder Navidrome scans, then delete `_shijhon`, let Navidrome scan,
check the result, and remove the missing files in its web interface. Then take the network and
`ND_EXTAUTH_TRUSTEDSOURCES` out of your Navidrome's settings and restart it, remove the
network with `docker network rm <name>-navidrome`, and delete the `shijhon` account under
**Users**.

### The usage export with your Navidrome

The cleanup needs [the usage export](#the-usage-export), which reads your Navidrome's
database read-only. Give the script your Navidrome's data folder, the one mounted as its
`/data` (it holds `navidrome.db`), or the name of its Docker volume (`docker volume ls`
lists them). The export runs as `PUID:PGID` and needs to be able to read those files: the
files of a Navidrome container that runs as root can be read by everyone, and so can those
of one that runs as your user.

Without it, Shijhon can't tell whether anyone used a catalog release it added: the cleanup
doesn't run, and the edition of an album whose songs were added cannot be changed, nor can
such an album be left with only its own songs. Everything else works. To add it later, add
`EXISTING_NAVIDROME_DATA='/path'` (a folder) or `EXISTING_NAVIDROME_VOLUME=name` (a volume)
and `COMPOSE_PROFILES=usage-export` to
`packaging/.env`, uncomment `usage_export_path` under `[navidrome]` in
`packaging/config/shijhon.toml`, and run `docker compose up -d` in `packaging/`.

### By hand

The same, from `packaging/`:

1. Write `.env` and the configuration as in the quick start's
   [steps by hand](quick-start.md#by-hand), steps 1 and 2, with `MUSIC_DIR` your Navidrome's
   music folder, and add to `.env`:

   ```dotenv
   SHIJHON_NETWORK=172.30.99
   COMPOSE_FILE=compose.yaml:compose.existing-navidrome.yaml
   ```

   In `config/shijhon.toml`, set `url` under `[navidrome]` to your Navidrome's address, and
   for the usage export follow [the section above](#the-usage-export-with-your-navidrome),
   or comment out `usage_export_path`.

2. Make Shijhon's network with that range, and connect your Navidrome to it
   ([above](#your-navidrome-trusts-shijhon)). It is named `shijhon-navidrome`, or
   `<name>-navidrome` with `COMPOSE_PROJECT_NAME=<name>` in `.env`. Other containers on it
   get addresses from `.128` up, so `.10` stays Shijhon's:

   ```sh
   docker network create --subnet 172.30.99.0/24 --ip-range 172.30.99.128/25 shijhon-navidrome
   ```

3. Create Shijhon's account in your Navidrome's web interface, under **Users**, as an
   admin, with a long random password. Put that password in `config/navidrome-password`,
   readable only by you, as in the quick start's step 3.

4. Start Shijhon, which pulls its image (with `compose.build.yaml` in `COMPOSE_FILE`,
   [to build it](#shijhons-image), add `--build`):

   ```sh
   docker compose up -d
   ```

### What Shijhon needs from Navidrome

- **Version 0.64.2**, unmodified, **not reachable from outside**. If it has a `BaseURL`,
  give it as the path of `[navidrome] url`
  ([under a path of your address](#under-a-path-of-your-address)).
- **A service account**, a Navidrome admin account used only by Shijhon, not a person's.
- **The same library files** in Shijhon's container, at `/music` there whatever path
  Navidrome has them at. They are mounted read-only, with only the placeholder folder
  writable. If you turn on **Also fix files in your music folder**
  ([how it works](how-it-works.md#each-artist-of-a-joined-credit)), mount the library
  writable for Shijhon instead (in `compose.yaml`, drop `:ro` from the `/music` line). Only
  files owned by Shijhon's user are changed.
- **`Scanner.PurgeMissing = never`**, its default. With another value, a placeholder that
  is gone for a moment would lose every user's favorites and playlist entries of it, so
  Shijhon then writes nothing into the library. Such actions are answered with the reason,
  and downloads get the add-on's own format. Shijhon reads the value from Navidrome's
  configuration while Navidrome's `DevUIShowConfig` is on (its default). With that off,
  set `[navidrome] purge_missing = "never"` yourself.

## Music imports

Optional [music imports](music-imports.md), where people upload their own music files,
need a dedicated writable folder of their own. Create it, give `PUID:PGID` access to it,
set `MUSIC_IMPORTS_DIR` to it in `packaging/.env`, and add the
[`compose.imports.yaml`](../packaging/compose.imports.yaml) overlay there too:

```dotenv
COMPOSE_FILE=compose.yaml:compose.imports.yaml
```

Then start from `packaging/` (with `--build` when you [build the image](#shijhons-image)):

```sh
docker compose up -d
```

With Shijhon [in front of a Navidrome you already run](#in-front-of-a-navidrome-you-already-run),
keep its second file in the list,
`COMPOSE_FILE=compose.yaml:compose.existing-navidrome.yaml:compose.imports.yaml`, and mount
the same folder into your Navidrome as `_imports` inside its music folder, read-only.

Compose and `./setup.sh` use the file set in `.env` on later runs, so keep the one you want
there ([in detail](reference/advanced-deployment.md#music-imports-in-detail)). Back up
the whole imports folder together with Shijhon's state: it holds people's original music,
not disposable catalog audio. Complete the administrator setup under **Collection → Import
music** before accepting uploads.

## Network and reverse proxy

The Compose file publishes Shijhon's port on every address of the machine, unencrypted,
for a network you trust. For access from outside, put a TLS reverse proxy in front:

1. Set `SHIJHON_BIND=127.0.0.1` in `.env`, so that Shijhon's port is published on this
   machine only. Otherwise a device that connects directly could appear to come from the
   proxy's address, and would be trusted.
2. List the proxy's address, and nothing else, in `[server] trusted_proxies`. For a proxy
   on the host, the configuration has the line, with the gateway of Shijhon's network
   (`.1` of `SHIJHON_NETWORK` in `.env`). Never list an address apps connect from directly.
3. Have the proxy append the client's address to `X-Forwarded-For` (`X-Real-IP` is not
   read) and send `X-Forwarded-Proto: https`, which marks the dashboard's cookie `Secure`.
4. Keep credentials out of the proxy's access log: apps send them in the query string
   (`p`, `t`, `s`), and Navidrome's web interface in the `X-ND-Authorization` header.

Steps 2 and 3 pass each app's address on to Navidrome, whose login limits count by it
([client addresses](reference/advanced-deployment.md#client-addresses)).

For agents connecting from elsewhere, set the agent address on the dashboard
([agent access](agent-access.md#turn-on-agent-access)) and have the proxy keep the `Host`
header and forward [the paths agents use](agent-access.md#with-a-reverse-proxy), two of
them at the root of the address.

### Under a path of your address

Shijhon can share a host name with other applications, for example at
`https://example.com/music/`.

1. Set `[server] path_prefix = "/music"` in `shijhon.toml`. The path begins with a slash,
   and its parts hold only letters, digits, `-`, `_`, `~` and `.`.
2. Have the proxy send everything under `/music/` to Shijhon with the path unchanged. It
   must not remove the prefix. Shijhon answers "not found" to any other path and never
   sends one on to Navidrome.
3. Give Navidrome the same path as its `BaseURL`, and name it in `[navidrome] url`, as in
   `url = "http://navidrome:4533/music"`. With the Compose file, `SHIJHON_PATH_PREFIX=/music`
   in `.env` sets Navidrome's part. On NixOS the module does both from
   `services.shijhon.settings.server.path_prefix`.

`./setup.sh` reads both settings when it runs again: it reaches Compose's Navidrome under
its path, checks Shijhon under the prefix and prints the addresses with it. An address of
your own Navidrome given to it may carry that Navidrome's `BaseURL` as its path.

Apps then use `https://example.com/music` as the server address, and the dashboard is at
`https://example.com/music/shijhon/`; Diagnostics shows the address for apps with the path.
The dashboard's cookies are limited to its path, and Navidrome's player cookie to the
music path, so the other applications on the host do not receive them. Shijhon reads the
prefix from its configuration only, never from a header such as `X-Forwarded-Prefix`.

A path is not a boundary for the browser's own security, though: applications on one host
name are one origin, so a page of one of them can run scripts that act on another's pages.
Share a host name only with applications you trust as you trust Shijhon, or give Shijhon a
host name of its own.

Navidrome may also stay at the root, or under another path: `[navidrome] url` always
carries Navidrome's own `BaseURL`, and Shijhon maps the one path to the other. Two things
then differ, and Shijhon says so in its log at startup. Navidrome's web interface does
not work through Shijhon, because Navidrome tells the browser its own path. The image
addresses and share links Navidrome writes into its answers carry its own path too,
unless you set Navidrome's `ShareURL` to Shijhon's public address with the prefix, such
as `https://example.com/music`.

For [agent access](agent-access.md#with-a-reverse-proxy), the agent address stays the
address without a path, and Shijhon adds the prefix itself.

## Shijhon's image

Each release of Shijhon is published as an image for Linux on x86-64 and ARM64,
`ghcr.io/jasshl/shijhon:<version>`, built from the release's tag by the project's release
workflow. The Compose file of a release names the image of that release, and
`docker compose up -d` pulls it. The image lists the packages it holds in
`/usr/share/doc/shijhon/`, and the release on GitHub has the same lists
([NOTICE](../NOTICE) says why).

The image is built from the checkout instead with a second Compose file,
[`compose.build.yaml`](../packaging/compose.build.yaml). That is needed for catalog
adapters, which are installed into the image as it is built, and in a checkout that is not
a release at its tag, such as one of the default branch, whose code no published image
holds. `./setup.sh` adds the file by itself in those cases, and with `--build`. When a
later run finds that the image it would pull is not the checkout's, it stops and says to
run `./setup.sh --build`. By hand, add the file to `COMPOSE_FILE` in `packaging/.env`,
after any other file you use:

```dotenv
COMPOSE_FILE=compose.yaml:compose.build.yaml
```

Then build and start with `docker compose up -d --build` in `packaging/`. A built image is
named for the Compose project, `shijhon:local` by default, so that each installation on a
machine has its own.

## Catalog adapters

Catalog adapters are the legacy way to get a catalog; an add-on's catalog needs nothing
installed ([catalogs](catalogs.md)). An adapter is installed into the image when it is
built, so an installation with adapters [builds its image](#shijhons-image). A published
one takes a line in `packaging/.env` and a build
([installing an adapter](catalogs.md#installing-an-adapter)). One that is not published is
installed from its wheel (`uv build --wheel` in the adapter's project): with Compose, add
the folder of wheels to the `shijhon` service's build in `compose.build.yaml`
([as shown](reference/advanced-deployment.md#catalog-adapters-in-detail)) and run
`docker compose up -d --build` in `packaging/`. Without Compose, build the image in the
checkout with:

```sh
docker build --build-context adapters=/path/to/wheels -t shijhon .
```

An adapter is code that runs inside Shijhon, with everything Shijhon reads: review it, and
the dependencies it brings, before you install it
([in detail](reference/advanced-deployment.md#catalog-adapters-in-detail)).

## The usage export

The cleanup has to know whether any user ever used a release. That is in Navidrome's
database, alongside its secrets and its users' passwords, so Shijhon's container does not
mount it. Instead the `usage-export` service, which has no network access, writes a small
file with only what the cleanup reads
([what it holds](privacy-and-security.md#what-the-cleanup-reads)). The Compose file sets
it up, and `[navidrome] usage_export_path` names the export.

To switch the cleanup on ([what it does](how-it-works.md#the-cleanup)), have the usage
export running early, since every daily check notes the uses it sees, even while the
cleanup is off. Look at what it would take out (`shijhon cleanup`, or "Run a dry run now"
on the Cleanup page), then set `[cleanup] mode = "on"` in the file or on that page.

## Operating

### Where the data is

The Compose file keeps the data in three Docker volumes, named with the Compose project's
name in front (`docker volume ls`): `shijhon_navidrome-data` (Navidrome's database and
cache), `shijhon_shijhon-data` (Shijhon's `state_dir`: its database, the snapshots taken
before upgrades, backup sets made with `shijhon backup`, downloads under way, the cover cache
and DASH songs) and `shijhon_usage-export`. `docker compose down` keeps them, and
`docker compose down -v` deletes them.

To keep one in a folder instead, give its absolute path in `.env` as `NAVIDROME_DATA`,
`SHIJHON_DATA` or `USAGE_EXPORT_DATA`. Don't do this with Docker Desktop, where a database
in a folder can be corrupted
([moving data into a volume](reference/advanced-deployment.md#moving-data-into-a-volume)).

### Backups

A backup set holds what has to agree for an installation to work: Shijhon's database,
Navidrome's database (its song IDs, accounts, favorites, playlists and plays) and the
placeholder folder's files, as they were at one moment, so that they can be restored
together. It also holds Shijhon's configuration file, a `README.txt` and a `manifest.json`
with the versions, counts and every file's size and checksum. It does not hold the service
account's password file: you give that again when you restore.

The backup job makes the sets. It is a container of its own, `backup`, that reads Shijhon's
data, Navidrome's data and the placeholder folder (read-only), writes only to its own
`backups` volume, and has no network. Shijhon never sees that volume or Navidrome's
database. It only pauses its library writes for the moment the job notes the three: about 30 ms
measured with 300 placeholders (it looks at every file of the placeholder folder during
the pause, after catching up with it beforehand, so a much larger folder pauses longer;
30 s at most). Plays, searches and pages go on; an album being added, a song's audio being
put in place or an import being published waits for that moment. It shows the job's last result
in the **Backups** section of the Diagnostics page. A set counts only when all three parts are in it and checked: every file against the
manifest, and Shijhon's records, the placeholder files and Navidrome's database against each
other. Otherwise the job tries again, then says why it failed, and keeps the sets it had.

The job is off until you turn it on. To have a set made every day and the newest seven kept,
add to `.env` in `packaging/` (`BACKUP_EVERY_HOURS` and `BACKUP_KEEP` change the two numbers)
and start it:

```sh
COMPOSE_PROFILES=backup
```

```sh
docker compose up -d backup
```

To make one set now, from `packaging/`:

```sh
docker compose run --rm backup --config /config/shijhon.toml backup \
    --navidrome-db /navidrome-data/navidrome.db --to /backups
```

It prints where the set went, what it holds and how large it is. A set takes about the size
of both databases and the placeholder folder (with saved audio, that can be gigabytes).
Placeholder files that did not change since the set before are shared with it as hard links,
after both copies were read and found equal, so seven sets of an unchanged library take
little more than seven copies of the databases. Shared files also share damage: if one is
damaged on the disk, every set that shares it is. The backups volume is on the same disk as
everything else, so copy sets to another device; that part is yours. A backup that would not
fit in the free space is not begun. To keep the sets in a folder instead of the volume, give
its absolute path as `BACKUP_DATA` in `.env`. It must be outside Shijhon's and Navidrome's
data and the music folder: the job refuses one it can see overlapping them, but inside a
container it cannot see every path of the host, so check it yourself.

To copy the newest set out, with the name the job printed:

```sh
mkdir -p ~/shijhon-backups && chmod 700 ~/shijhon-backups
docker compose cp backup:/backups/shijhon-backup-20261127T030000Z ~/shijhon-backups/
```

(`docker compose cp` needs the `backup` container; with the schedule off, use
`docker run --rm -v shijhon_backups:/backups:ro -v ~/shijhon-backups:/out alpine cp -a
/backups/shijhon-backup-20261127T030000Z /out/`, the volume named for your Compose
project.)

A set is not the whole installation. Back these up as well:

- Your music, as you already back it up.
- With music imports enabled, the imports folder, at the same moment as a set
  ([imports and backups](#imports-and-backups)).
- `.env`, the service account's password file in `config/`, and any other place where
  settings come from the environment.
- With **Also fix files in your music folder** on, your music folder from the same time:
  Shijhon's records say how to undo the artist tags it changed there.

### Practicing a restore

A practice restore follows the restore steps below with a set, into a throwaway scratch
copy, without touching the installation. It checks every file of the set against the
manifest and both databases' integrity, installs the parts in the scratch copy as a restore
does, opens and migrates Shijhon's database there, and checks Shijhon's records, the
placeholder files and Navidrome's database against each other. Then it starts a throwaway
Navidrome on the copy - with no network, its scanner and external services off - and asks
it as each account itself: a favorite as the account whose favorite it is, a playlist as
its owner with its songs in order, and a catalog placeholder's audio, which must be the
set's file byte for byte. In Docker, from `packaging/`:

```sh
./practice-restore.sh shijhon-backup-20261127T030000Z
```

It runs a one-off container of the same Navidrome image on a scratch volume alone (its
libraries pointed into the scratch copy), and removes both at the end, or at the start of
the next practice if this one was killed outright. When your installation sets
`ND_PASSWORDENCRYPTIONKEY` for Navidrome, set it in the shell for the script too. It ends with "practice restore completed" (exit status 0), "checked
the files only" when no Navidrome could be started (3), or with what failed (1).

### Restoring

A restore puts a set back with everything stopped. Practice it first. The steps below are
separate on purpose: go on to the next only when the one before ended as it says. In them,
`SET` is the set's folder name, the volume names start with your Compose project's name
(`shijhon_` by default), and `/path/to/your/music` is your music folder (`MUSIC_DIR` in
`.env`). Navidrome's data is the volume `shijhon_navidrome-data`; with your own Navidrome
(`compose.existing-navidrome.yaml`), use its data folder or volume instead
(`EXISTING_NAVIDROME_DATA` or `EXISTING_NAVIDROME_VOLUME`). With `SHIJHON_DATA` or
`BACKUP_DATA` in `.env`, use those folders in place of the volumes.

1. Stop everything, from `packaging/`: `docker compose stop` (Shijhon, the bundled
   Navidrome, the usage export and the backup job). With your own Navidrome, stop it too.

2. Keep a copy of what is there now, so that you can go back if something goes wrong:

   ```sh
   mkdir -p ~/shijhon-before-restore
   docker run --rm --network none -v shijhon_shijhon-data:/data:ro \
       -v shijhon_navidrome-data:/navidrome:ro -v /path/to/your/music/_shijhon:/placeholders:ro \
       -v ~/shijhon-before-restore:/out alpine sh -ec \
       'cp -a /data /out/data && cp -a /navidrome /out/navidrome && cp -a /placeholders /out/placeholders' \
       && echo "kept in ~/shijhon-before-restore"
   ```

3. Put the set's three parts in place. Each database is copied beside its place under a
   temporary name first, so a copy that fails leaves the working one as it is; only then
   are its `-wal` and `-shm` files, which belong to the database being replaced, removed
   and the copy renamed. The files keep their owners, and the placeholder files their
   modification times (Navidrome compares them with those in its restored database) and
   become readable again (a set keeps them private). At the end the installed parts are
   compared with the set:

   ```sh
   SET=shijhon-backup-20261127T030000Z
   docker run --rm --network none -e SET="$SET" -v shijhon_backups:/backups:ro \
       -v shijhon_shijhon-data:/data -v shijhon_navidrome-data:/navidrome \
       -v /path/to/your/music/_shijhon:/placeholders alpine sh -ec '
     s=/backups/$SET; test -f "$s/manifest.json" && test -d "$s/placeholders"
     shijhon=$(stat -c %u:%g /data); navidrome=$(stat -c %u:%g /navidrome)
     cp "$s/shijhon.sqlite3" /data/restored.sqlite3 && cp "$s/navidrome.db" /navidrome/restored.db
     chown "$shijhon" /data/restored.sqlite3 && chown "$navidrome" /navidrome/restored.db
     rm -f /data/shijhon.sqlite3-wal /data/shijhon.sqlite3-shm
     rm -f /navidrome/navidrome.db-wal /navidrome/navidrome.db-shm
     mv /data/restored.sqlite3 /data/shijhon.sqlite3 && mv /navidrome/restored.db /navidrome/navidrome.db
     find /placeholders -mindepth 1 -delete && cp -a "$s/placeholders/." /placeholders/
     chown -R "$shijhon" /placeholders && chmod -R u=rwX,go=rX /placeholders
     cmp "$s/shijhon.sqlite3" /data/shijhon.sqlite3 && cmp "$s/navidrome.db" /navidrome/navidrome.db
     diff -r "$s/placeholders" /placeholders' && echo restored
   ```

   Go on only when it printed `restored`. If it stopped with an error, start nothing: run
   it again, or put back what step 2 kept.

4. Put back what is not in a set. If the configuration changed since, copy the set's
   `shijhon.toml` into `config/`. Give the service account's password file again (in
   `config/`, as `[navidrome] password_file` names it), with the password that account has
   in the restored Navidrome. With music imports, restore the imports folder from the same
   time ([imports](#imports-and-backups)).

5. Start everything: `docker compose start` (and your own Navidrome first, if you have
   one).

The restore brings everything back to the set's moment: what was added, played, made a
favorite or put in a playlist since is gone. Favorites are Navidrome's; Shijhon's note of
who added a catalog song as a favorite is history, and may be a moment behind them. A set made by an earlier Shijhon version is
restored with that version or a later one, which migrates it at its start
([in detail](reference/advanced-deployment.md#backups-in-detail)).

### Imports and backups

Music imports are not in a backup set, although Shijhon's database holds their records:
they are original music, and need a recovery point of their own. Make it at the same
moment as a set: stop Shijhon (`docker compose stop shijhon`), copy the whole imports
folder, hidden files included, with its hard links kept (for example
`tar -C /path/to/imports -cpf imports.tar .`, or `cp -a` within one disk), make a set while
Shijhon is stopped (`docker compose run --rm backup ...` as above: the job then holds
Shijhon's lock), and start Shijhon again. To restore, put both back, the imports into the
existing folder, never a new one: Shijhon recognizes the folder by its identity on the
disk, and refuses one that was recreated ("The retained import root changed"). On a new
disk the imports folder is a new folder: imports cannot be restored there; a restore then
keeps your imported music only as files you can import again
([storage and recovery](music-imports.md#storage-and-recovery)).

### Health and readiness

`shijhon check` says whether apps can use your library through Shijhon, and what is not
ready yet with what to do about it. Apps can use it once Shijhon's service account signs in
to Navidrome, the configured library is there and Shijhon has read it once. The check also
says whether catalog albums can be added, whether a catalog is chosen and answering, and
whether the add-ons that deliver audio are working. In `packaging/`:

```sh
docker compose exec shijhon shijhon check
```

Its exit status is 0 when apps can use the library, 3 when Shijhon answers but something is
not ready yet (also while it starts), and 1 when Shijhon doesn't answer or something else
answers in its place, such as a reverse proxy's error page. `--wait SECONDS` asks again until it is
ready, and `--url` gives Shijhon's address when it isn't the configuration's. `setup.sh`
ends with this check.

`/health` at Shijhon's address answers the same for Docker's health check, uptime monitors
and reverse proxies, without signing in: `200` when apps can use the library and `503`
otherwise, with a short JSON body of states (`navidrome`, `library`, `writes`, `catalog`,
`audio`) and no addresses, names or versions. Shijhon looks at Navidrome for it at most
every ten seconds, however often it is asked. The Compose file's health check asks it at the configuration's address
(`python -m shijhon.health --config /config/shijhon.toml`), so
`docker compose ps` shows Shijhon as healthy once apps can use the library. A first start
reads the whole library first, so failures only count after ten minutes. A monitor that
should only tell whether Shijhon runs at all can accept `503` too, as long as the body is
Shijhon's (it has `"serving": true`), so that a proxy's own error page doesn't pass: the
dashboard and the check say why it isn't ready.

### Restarting

**Restart Shijhon**, on the Diagnostics page and wherever a saved setting waits for a
restart, shuts Shijhon down cleanly, and Docker or your service manager starts it again.
It stops nothing if the configuration file has an error or names another address or port.
A song that is playing may have to be started again.

The Compose file's `restart: unless-stopped` starts it again; **a container run without a
restart policy stays stopped after you press it.** Outside a container, set `[server]
restart_by_supervisor = true` under a service manager that restarts Shijhon after an exit
([in detail](reference/advanced-deployment.md#restarting-and-stopping)).

### Upgrades

- Read [CHANGELOG.md](../CHANGELOG.md) first. Between beta versions the configuration can
  change.
- Update the checkout to the new release's tag: `git fetch --tags`, then
  `git checkout v<version>`.
- Pull the new release's image and start it, in `packaging/`:
  `docker compose pull && docker compose up -d`. When the image is
  [built here](#shijhons-image), build it again instead: `docker compose up -d --build`.
  The line in `.env` installs its adapters again; a folder of wheels has to be given again.
- Stay on the Navidrome version the Shijhon release is tested with.
- With music imports enabled, back up the whole imports folder before upgrading.

Shijhon's database migrates itself at startup, and an older Shijhon does not start on a
database a newer one migrated. Before it migrates, the first start writes a checked
snapshot of Shijhon's database into `snapshots` in Shijhon's volume. To be able to roll
back completely, make a backup set before you upgrade ([backups](#backups)): it holds
Navidrome's database and the placeholder folder from the same moment, and the earlier
version restores it.

When the snapshot cannot be written (not enough free space, a folder it cannot write, or
a damaged database), Shijhon upgrades and starts without it. Its log says why
(`docker compose logs shijhon` in `packaging/`), administrators see a line at the top of
every dashboard page until one of them dismisses it, and it is reported once when
[notification](configuration.md#notifications) addresses are set. Free some space or fix
the folder, so that the next upgrade can take its snapshot, and make a backup now with
`shijhon backup` ([backups](#backups)). `upgrade_snapshots = false` (or
`SHIJHON_UPGRADE_SNAPSHOTS=false`) migrates without a snapshot. The
[details](reference/advanced-deployment.md#upgrades-in-detail) cover the snapshots' names,
a damaged database, and what each schema changed.

To go back, stop Shijhon, restore the snapshot and what changed with it, and only then
start the earlier version ([restoring](reference/advanced-deployment.md#restoring-a-snapshot)).
Work done after the upgrade is lost then. The snapshot holds only Shijhon's database:
keep the earlier configuration if you change it for the new version.

### Docker Desktop on macOS and Windows

For a first look only; Shijhon is meant to run on a Linux host. Keep the data in Docker
volumes, the default: in a folder of the Mac or Windows disk, Navidrome's database can be
corrupted, and a Navidrome account created while the server runs is lost. Every device
that connects directly reaches Shijhon from one address, so one that keeps sending an old
password keeps that user out on all of them, 20 seconds at a time.

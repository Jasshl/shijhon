# Quick start with Docker Compose

```sh
git clone --branch v0.11.0 https://github.com/Jasshl/shijhon && cd shijhon
./setup.sh
```

This checks out the latest release, by its tag. Shijhon needs a Linux host; Docker
Desktop on macOS and Windows is for a first look only. The script runs on Linux and macOS;
on Windows, run it inside WSL. It has not been tested in WSL yet. Run it in the checkout,
the `shijhon` folder that `git clone` made.

It first asks whether to set up a new Navidrome or to put Shijhon in front of one you
already run. For a new one it asks where the music is, for a username and a password for
your own account, and for the port apps connect to (4533 by default, or the next free
one). It then creates a folder of its own, `_shijhon`, in the music folder, sets up your account and an
admin account named `shijhon` for Shijhon's own use, pulls Shijhon's image for this
release from the GitHub container registry, and starts everything. The answers are saved
in `packaging/.env` and `packaging/config/shijhon.toml`. If you run the script again, it
continues from what is already there. `./setup.sh --help` lists its options. With the
answers given as options and `--no-questions`, it asks nothing, so it also runs without a
terminal:

```sh
./setup.sh --no-questions --music /path/to/music --user yourname --password-file /path/to/file
```

The script builds the image from the checkout instead, which takes a few minutes, when you
install catalog adapters, when the checkout is not a release at its tag (a development
checkout), or with `--build` ([Shijhon's image](deployment.md#shijhons-image)).

A second installation on the same machine needs a checkout of its own and a Compose
project name of its own. Run the script in that checkout as
`COMPOSE_PROJECT_NAME=name ./setup.sh`. The script saves the name in that checkout's
`packaging/.env`, so the installation gets its own volumes and network, and its own image
when the image is built. Every later Compose command in that `packaging/` folder acts on
it, in any terminal.

Already running Navidrome? Answer `running`, and Shijhon goes in front of it. Navidrome
keeps its accounts, IDs, playlists and favorites
([deployment.md](deployment.md#in-front-of-a-navidrome-you-already-run)).

The [Compose file](../packaging/compose.yaml) runs Navidrome behind Shijhon, reachable
only through it, and keeps the data of both in Docker volumes ([where the data
is](deployment.md#where-the-data-is)).

At the end the script checks whether apps can use your library and prints the result,
with the steps left when something isn't ready yet, then the address apps connect to and
the dashboard's address. You sign in to apps and the dashboard with the account it created.
To check again later, run `docker compose exec shijhon shijhon check` in `packaging/`
([health and readiness](deployment.md#health-and-readiness)).

## Connecting

Connect your apps to Shijhon at the address the script printed. With the default port that
is `http://<this machine's address>:4533` from other devices, and `http://127.0.0.1:4533`
on this machine. When the script cannot tell this machine's address on the network, it
says where to find it. The dashboard's Diagnostics page shows the address too. If an app
asks for the server type, choose **Subsonic** (or OpenSubsonic), even when it offers
Navidrome. Its Navidrome option uses Navidrome's own API for some or all of what the app
shows, and that API shows the library without the catalog ([known
issues](known-issues.md#before-you-install)). Navidrome's web interface, where you add
other people's accounts, is at `/app`. The dashboard is at `/shijhon/`. To check the
installation, play something from your library and look at the dashboard's Diagnostics
page.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/dashboard-diagnostics-dark.png">
  <img width="640" src="images/dashboard-diagnostics-light.png" alt="The Diagnostics page: Navidrome's status and address, and each add-on's health">
</picture>

Music you add to the music folder later appears in apps by itself. Once Navidrome has
scanned it, this usually takes a minute or two, and at most about five minutes.
**Collection → More → Refresh music** on the dashboard shows it at once.

Apps show **All** by default: your imports and favorites, plus everything Shijhon added
from the catalog for you. You can switch to another library on the Collection page ([your
collection](collection.md)).

To upload your own music files, enable the optional
[music-import storage](deployment.md#music-imports) and open **Collection → Import music**.
Before the first import, an administrator chooses which account counts as the importer
of the music already on the server. After that setup, new accounts start empty, and each
person's uploads join their **Original imported library** and **All**. Other people can
add shared music to their own libraries without it counting as their import.

The connection is not encrypted, as with a plain Navidrome, so use it only on a network
you trust. For access from outside, put a TLS reverse proxy in front
([deployment.md](deployment.md#network-and-reverse-proxy)).

## What to add next

Music from outside the library shows and plays only through add-ons. Until one is added,
apps show the library as Navidrome would. The Add-ons page lists these steps for a new
installation and ticks each one off.

1. On the dashboard's **Add-ons** page, add each add-on by its address and arrange which
   are tried first ([add-ons](add-ons.md)). An add-on supplies audio, a catalog, or
   both. With no add-on at hand, the separate
   [demo add-on](add-ons.md#the-demo-add-on) serves real, openly licensed music.
2. Until a catalog is chosen, apps show only your library. On the **Add-ons** page,
   press **Use its catalog** on the add-on whose catalog you want; Shijhon saves the choice
   and restarts. The **Catalog** page offers the same choice
   ([catalogs](catalogs.md#the-catalog-of-an-add-on)). Searches and artist pages in apps
   then include its releases. **Play a test song** on the Add-ons page checks that an
   add-on with audio delivers one, before you try an app
   ([add-ons](add-ons.md#play-a-test-song)). A catalog adapter, a separately installed
   package, is the legacy option ([catalog adapters](catalogs.md#catalog-adapters-legacy)).
3. Optionally, connect AI agents over MCP to make playlists and add albums
   ([agent access](agent-access.md)). The script asks for the agent address, which is
   Shijhon's HTTPS address. You can also enter it later on the dashboard. The
   **Playlists** page then shows the address to add in an agent app.

## A first look without your music

To see Shijhon work before installing it, start the throwaway setup. It runs a new
Navidrome with an empty library, Shijhon, and the
[demo add-on](https://github.com/Jasshl/shijhon-addon-demo) as its catalog and audio, so
searches find real, openly licensed music at once. It needs Docker and Git, touches no
music folder, and listens on this machine only. The demo add-on is built from its own
checkout, which the setup expects beside Shijhon's (`DEMO_ADDON_CONTEXT` names another
place). Clone it there, from Shijhon's checkout, and choose a password:

```sh
git clone https://github.com/Jasshl/shijhon-addon-demo ../shijhon-addon-demo
DEMO_PASSWORD='a password you choose' docker compose -p shijhon-demo -f packaging/compose.demo.yaml up -d --build
```

Sign in as `admin` with that password. The dashboard is at
`http://127.0.0.1:4534/shijhon/`, and an app connects to `http://127.0.0.1:4534` as a
Subsonic server. Search for a word such as "piano", play a song, and favorite one to see
its album join the library; the app shows it after its next sync. `DEMO_PORT` names
another port. While it runs, the demo add-on asks the Internet Archive for what you
search and play ([the demo add-on](add-ons.md#the-demo-add-on)).

Remove it with everything it stored:

```sh
docker compose -p shijhon-demo down --volumes
```

Give `-p shijhon-demo` on both commands. The project name keeps the demo apart from an
installation on the same machine, whose own project name (`COMPOSE_PROJECT_NAME`, in your
shell or in `packaging/.env`) Compose would otherwise use for the demo too. If
`docker compose ls` already lists a project named `shijhon-demo` that is not this demo,
use another name in both commands.

It is not an installation to keep: it has one account, no backups and no cleanup. For
that, run `./setup.sh` as above.

## By hand

These steps make the same installation by hand. Run the commands in the checkout's
`packaging/` folder (`cd shijhon/packaging`), where the Compose file is.

1. **Write `.env`**, and create `_shijhon` before the first start (otherwise Docker
   creates it owned by root). The containers run as `PUID:PGID` (1000:1000 unless set),
   and that user must be able to read the music. The music folder is mounted read-only,
   except `_shijhon`.

   ```sh
   cat > .env <<EOF
   MUSIC_DIR=/path/to/music
   PUID=$(id -u)
   PGID=$(id -g)
   EOF
   . ./.env
   mkdir -p "$MUSIC_DIR/_shijhon"
   ```

   You can also set these in `.env`:

   - `SHIJHON_PORT=4533`, the port apps connect to.
   - `SHIJHON_BIND=127.0.0.1`, to accept connections from this machine only.
   - `SHIJHON_NETWORK=172.30.99`, the first three numbers of Shijhon's Docker network.
     Set it when Docker says "Pool overlaps" because another network has that range.
   - `NAVIDROME_DATA`, `SHIJHON_DATA` and `USAGE_EXPORT_DATA`, to keep that data in a
     folder instead of a Docker volume. Don't use them with Docker Desktop.
   - `COMPOSE_PROJECT_NAME=name` for a second installation on the same machine, which then
     gets its own volumes and network.

2. **Copy the configuration** and keep it private: it will hold a password, add-on URLs
   and catalog access. The example needs no change.

   ```sh
   mkdir -p config
   cp shijhon.example.toml config/shijhon.toml
   chmod 600 config/shijhon.toml
   ```

3. **Start Navidrome, then create the accounts.** The first is Shijhon's service account,
   an admin account used only by Shijhon. The second is your own. Each command asks for
   that account's password. Put the service account's password in
   `config/navidrome-password`, and keep it private like the configuration. Both files
   must be readable by `PUID`.

   ```sh
   docker compose up -d navidrome
   until docker compose logs navidrome | grep -q "server is ready"; do sleep 1; done
   docker compose run --rm -it navidrome user create -u shijhon --admin
   docker compose run --rm -it navidrome user create -u yourname --admin
   (umask 077; read -rs pw && printf '%s\n' "$pw" > config/navidrome-password && unset pw)
   chmod 600 config/navidrome-password
   ```

4. **Start everything** (the first start pulls Shijhon's image), then
   [connect your apps](#connecting). The second command shows Shijhon's log until you
   press Ctrl-C:

   ```sh
   docker compose up -d
   docker compose logs -f shijhon
   ```

   To build the image from the checkout instead, add
   `COMPOSE_FILE=compose.yaml:compose.build.yaml` to `.env` first and start with
   `docker compose up -d --build` ([Shijhon's image](deployment.md#shijhons-image)).

# Development

[CONTRIBUTING.md](../CONTRIBUTING.md) has the rules for changes.

## Setup

- [uv](https://docs.astral.sh/uv/) (installs Python 3.12 and the dependencies)
- ffmpeg on `PATH`, for the tests' synthetic audio
- Network access on the first test run: the pinned Navidrome release and the Subsonic XML
  schema are downloaded once, checked against their SHA-256 and cached in
  `~/.cache/shijhon` (`SHIJHON_TEST_CACHE` changes the location)

```sh
uv sync
uv run pytest -n auto      # all default suites, in parallel
uv run ruff check . && uv run ruff format --check . && uv run mypy
```

To run from source: `uv run shijhon --config /path/to/shijhon.toml serve`, with a
configuration kept outside the repository.

For native Linux packaging, `nix build .#shijhon` uses `uv.lock` and `flake.lock`.
`nix flake check` checks the installed versions, CLI, assets and adapter discovery, the
refusal of an untested Navidrome version, what the module makes of a Navidrome people
bring (`tests/nix/options.nix`), and runs the NixOS service with its Navidrome in virtual
machines, one of them with an admin account there before Shijhon's (`tests/nix/vm.nix`;
slow without KVM). [NixOS](nixos.md) covers the service, and
[its reference](reference/nixos.md#catalog-adapters) covers adapter composition. Keep
`uv.lock` unchanged unless application dependencies change; update Nix inputs deliberately.

## Checks

- `tests/unit/`: single components.
- `tests/acceptance/test_<letter>_*.py`: against a real, disposable Navidrome. A, requests
  passed on as they are; B, credentials and who the caller is; C, placeholder audio and
  adding releases; D, tags; E, IDs that survive; F, owned files left alone; G, catalog
  views; I, completing albums you own part of and the background check; J, search and
  catalog entries, in JSON and XML;
  K, delivery from add-ons; L, owned recordings behind placeholders; M, the cleanup and
  the usage export; N, the network policy; Q, the dashboard; R, stops in the middle of
  library writes, and playlists (discovery, described, imports, music facts); S, the
  catalog of an add-on and audio preparation; T, the restart. Collections, music imports,
  agent access and personal access have modules named for them.
- `tests/harness/`: what the suites share: a Navidrome per test module, synthetic albums,
  a test client for every login style, a scriptable add-on, a fake AudioMuse-AI with the
  answers of its source, the made-up catalog's records with injected failures, and a
  stand-in Internet Archive with invented releases for the demo catalog.
- `tests/demo-catalog`: the made-up catalog the tests use (`kind = "demo"`), a
  development-only package that the wheel and the image do not contain.

Markers: `canary` (the suites a Navidrome upgrade must pass,
[below](#a-new-navidrome-version); also in the default run), `live` (opt-in, real add-ons
or catalogs), `client` (playback in a real audio player).

- **Timing tests can fail once on a busy machine**, most often among `test_K_*`. Run a
  failing one alone before you conclude anything.
- **The tests in `tests/client/` need a Mac that can play audio.** With the screen
  locked or the lid closed they fail.
- **Tests that make a folder read-only fail when run as root.**
- **Keep `--basetemp` out of `/tmp` on macOS.** Files there get the group `wheel`, and the
  artist-list tests then skip them as another group's files and fail.

Fixtures that compare native metadata across requests call `nd.wait_artwork()` after
`nd.scan()`: scan completion does not include Navidrome's background artwork queue.
Fixtures that enumerate the selected library use `prepare_collection` (or
`refresh_collection` after their own sign-in) to await its complete source snapshot;
the application also prepares it in the background with its service account as it
starts (`SourceRefresh.run`).

When matching or title normalization changes can turn a negative album match into a
match, increment `MATCH_REVISION` in `matching/matcher.py`. This lets existing negative
results be checked again without discarding the plans of albums shown complete or
administrators' decisions.

### The setup script

`setup.sh` is POSIX `sh`, for the shells and tools Linux and macOS come with.
`tests/unit/test_setup_script.py` runs it with a stand-in `docker` that records every
call. `uvx --from shellcheck-py shellcheck -s sh setup.sh` must be clean. Rehearse a change
with real Docker too, in a temporary checkout with a music folder and a Compose project
name (`COMPOSE_PROJECT_NAME`) of its own, and remove its volumes afterwards. A temporary
checkout is a development checkout, so the script builds the image there.

The continuous integration does the same on Linux in its `setup` job: `setup.sh` without
questions, with invented music, then `tools/smoke.py` through Shijhon's address (`ping`, a
scan, `search3` finding the song, and the song's stream at its full size). The script works
against any installation: `python3 tools/smoke.py --url http://127.0.0.1:4533 --user NAME
--password-file FILE --query TITLE`. Its `image` job builds the image natively on
`linux/amd64` and `linux/arm64`. The workflows' actions are pinned to commits, with the
release in a comment; `uvx --from actionlint-py actionlint` checks them.

### The practice restore on a Mac

`shijhon practice-restore` starts its throwaway Navidrome on Linux only, where Navidrome can
trust a user header from its own socket alone. On a Mac, `SHIJHON_PRACTICE_LOOPBACK=1`
lets it trust loopback instead for the practice's short life, so that the tests cover it;
any local process could then ask that Navidrome about the copy meanwhile, so never set it
for an installation.

### Tests with real add-ons and an audio player

- `SHIJHON_LIVE_CONFIG=/path/outside/repo/devserver.toml uv run pytest -m live` tests each
  configured add-on alone (cold start, seek, replay, `HEAD`), and with
  `SHIJHON_LIVE_SEARCH=<term>` the configured catalog. Timings and status codes, never
  URLs or settings, are written next to the configuration.
- `uv run pytest -m live -s tests/live/test_live_demo_catalog.py` asks the real Internet
  Archive a handful of requests through the demo catalog and prints counts and timings.
- `tests/client/` runs `tools/avcheck.swift`, a headless AVFoundation player, against
  Shijhon with the fake add-on: play, seek and download. It runs with the default suite on
  macOS with the Swift toolchain, and is skipped elsewhere.

### Checks with real apps

The suites show what the server answers; what an app does with it is only established
with the app. One app is enough. Choose the flows below that the change affects, and
note the app's version and result. The suites already check XML answers against the
schema:

1. Sign in with a password and with a salted token.
2. Search: catalog results after your own, no duplicate albums, artist pictures.
3. An artist page: your releases and the catalog's, singles and EPs labeled, no
   duplicates.
4. A partly owned album: the complete track list; your tracks play your files; the
   album's cover and type unchanged.
5. A catalog album: play, seek, skip; the next track starts quickly.
6. Favorite a catalog track; add catalog tracks to a playlist (one twice); look at
   both in Navidrome and on a second device.
7. The play queue on a second device; scrobbles and play counts.
8. Save a catalog track for offline use; play one at a lower bitrate setting.
9. Playback in a car interface, where the app has one.
10. A placeholder whose add-on delivers another format than its silent file's (AAC for a
    FLAC placeholder) plays.
11. What Navidrome does alone stays as it is: lyrics, genres, random and starred lists,
    your own covers.
12. A radio started from a catalog song and from a catalog artist, and from a song and an
    artist in your library, with Last.fm set up on the Playlists page, and once by an
    account without Last.fm (ListenBrainz alone): it has catalog songs and your own, they
    play, and one of them can be added to a playlist. Similar artists on a catalog
    artist's page and on a library artist's page open.

## The development instance

`tools/devserver.py` runs the pinned Navidrome and Shijhon, registers add-ons and writes
chosen catalog releases as placeholders, for checks with real apps. Copy
`tools/devserver.example.toml` **outside the repository** (it holds add-on addresses) and
run:

```sh
uv run python tools/devserver.py --config /path/outside/repo/devserver.toml --state var/devserver
```

State survives restarts (`--reset` starts over). Requests are logged without credentials
in `<state>/requests.log`.

## Source map

Under `src/shijhon/`:

| Package | What is in it |
|---|---|
| `app.py`, `cli.py`, `config.py`, `log.py` | The ASGI app, the command line, the settings, logging without credentials |
| `access.py`, `locks.py` | Current Navidrome identity and library grants for personal features; per-key locks |
| `proxy/` | The app-facing proxy: forwarding, credentials first, who the client is, Subsonic answers in JSON and XML |
| `navidrome/` | Shijhon's own calls to Navidrome, startup checks, scans, usage and the usage export |
| `catalog/` | The catalog interface, adapters as plugins, the contract kit, caching, edition de-duplication, covers, the catalog of an add-on |
| `views/` | Catalog items as apps see them: IDs, entries shaped like Navidrome's, additions to searches and artist pages, albums shown complete, radio (similar songs and artists), actions that add a release |
| `placeholders/` | Writing releases into the library and recovering interrupted writes; the silent files and their tags |
| `matching/`, `fill/` | Matching an owned album with a catalog release; completing it when it is used, an administrator's edition changes, the background check, and the track lists of added releases read again |
| `delivery/` | Add-ons: the protocol client, routing and streaming, DASH, download-first, limits, warm-ahead, the network policy, add-ons served inside Shijhon (`inprocess.py`) |
| `demo/` | The demo catalog: netlabel releases at the Internet Archive, an add-on served inside Shijhon at its own address, which a new installation's Add-ons page shows |
| `playlists/` | Discovery mixes, described playlists and playlist imports: frozen previews, listening-history and AI connections, Last.fm's similar songs and artists and ListenBrainz's listened together (`listenbrainz.py`), verified publication to Navidrome |
| `agents/` | OAuth sign-in and the MCP tools for remote agents ([agent access](agent-access.md)): playlists, song facts, catalog releases added to an account's library (`library.py`), and an administrator's album completion and server status (`admin.py`) |
| `music_imports/` | Private reviewed imports of retained original music files: staging, header checks, publication, removal and restore ([music imports](music-imports.md)) |
| `downloads/` | Account-scoped playlist audio preparation, saved jobs and progress; uses the ordinary verified download path |
| `artist_lists/` | Each artist of files that name several in one text: the exact-names check, the catalogs' lists, the stop-safe write of library files, the background pass ([how it works](how-it-works.md#each-artist-of-a-joined-credit)) |
| `audiomuse/` | The optional AudioMuse-AI connection ([sound analysis](sound-analysis.md)): its client, the sync of its analysis into `sound_facts`, and the sound-facts interface for playlists |
| `collection/` | Per-user libraries and hand choices, the favorites, imported playlists and recorded activity that bring albums into them, structural local index (and the songs Shijhon wrote since its last refresh), frozen bulk changes and Undo |
| `new_releases.py` | Each account's followed artists (by their affinity in the taste profile), the daily check of their catalog releases and the list saved for the newest albums ([how it works](how-it-works.md#new-releases)); the list in apps is `views/newest.py` |
| `taste/` | Each person's taste: the play, now-playing and exposure logs and the skips derived from them, steering with Undo, and the artist profile recomputed in the background ([reference](reference/taste.md)) |
| `cleanup.py` | Taking unused releases out again |
| `notifications.py` | Notifications of states that need a person, sent through Apprise: what is sent and when, the states kept across restarts |
| `dashboard/` | The dashboard, generated from the settings' definitions |
| `store/` | SQLite access, migrations, the one-writer lock |

[Known gaps](reference/known-gaps.md) lists what is known not to be right yet.

## The add-on protocol

The protocol is the one Eclipse Music uses; its
[add-on developer guide](https://eclipsemusic.app/docs) is the reference. BitChord's
([its guide](https://bitchord.kushagrasingh.in/docs)) is a close variant: the same
`/manifest.json`, `/search` and `/stream/{id}`, with no ISRC or title lookup, so Shijhon
finds songs at such an add-on through its search. Of BitChord's additions Shijhon reads
`allowDownloads`. What Shijhon sends and reads, the catalog endpoints, the availability
extension and the limits: [the add-on protocol](reference/add-on-protocol.md).

## Writing a catalog adapter

A catalog adapter is a package of its own that makes one catalog available to
Shijhon. An independent adapter - one that contains no code copied from Shijhon; importing
its modules and implementing its interface is fine - may be under any license
([NOTICE](../NOTICE)). Shijhon finds installed adapters through the entry point group
`shijhon.catalogs`:

```toml
# the adapter's pyproject.toml
[project]
name = "shijhon-catalog-example"
dependencies = ["shijhon"]          # with the versions the adapter works with

[project.entry-points."shijhon.catalogs"]
example = "shijhon_catalog_example:adapter"       # [catalog] kind = "example"
```

`demo`, `addon` and `none` are taken. An adapter uses `shijhon.catalog.base` (the
interface, `CatalogError`), `model` (the data), `plugin` (the declaration) and
`contract` (the checks); the package is typed.
[`shijhon-catalog-musicbrainz`](https://github.com/Jasshl/shijhon-catalog-musicbrainz)
is a complete example.

**The catalog** implements `base.Catalog`: `search`, `album` (with all its tracks),
`song`, `songs_by_isrc`, `artist`, `artist_releases`, `top_songs`, `artists_of`, `artwork`,
`aclose`, and optionally `check` (one small request for the dashboard's "Check now"),
`album_of` (the album of a song that does not name it) and `remember` (for a catalog
that cannot be asked for one song). It only fetches and translates: caching, request
coalescing, edition de-duplication and the background check's pacing are Shijhon's.

- `key`: lower-case letters and digits, starting with a letter. It is in every ID and
  saved match (`sh.al.<key>.<id>`): never change it once a library holds its items.
  `region`: the market the answers are for, `""` for none.
- Item IDs are the catalog's own, of letters, digits and dots.
- Items are complete and typed as `model` says: lengths in milliseconds above 0, ISRCs in
  upper case, dates as `YYYY`, `YYYY-MM` or `YYYY-MM-DD`, tuples not lists, `explicit` and
  `clean` flags when the catalog has them.
- A release whose tracks could not all be read says `incomplete`: it never completes an
  album. One without disc and track numbers numbers them in its list's order and says
  `numbered = False`.
- An artwork template is an http(s) address with `{w}` and `{h}` where the size goes,
  nothing else left open. `artwork(url)` fetches only the catalog's own image addresses,
  refuses any other (`CatalogError("invalid", …)`), and returns a raster image (JPEG,
  PNG, GIF or WebP) with its content type. Apps also get the image addresses themselves, unless the catalog says
  `client_artwork = False`.
- Every failure is a `CatalogError` with its kind (`not_found`, `unauthorized`,
  `rate_limited`, `unavailable`, `invalid`) and a short reason that never holds an
  address, a token or another secret.
- The adapter keeps to its catalog's request limits itself. When a search takes longer
  than `[search] budget_seconds`, its notes say which value lets a first search show the
  catalog's results.
- Network access goes through `context.http()`: a client under Shijhon's network policy,
  with the configured timeout.

**The declaration** is a `plugin.Adapter`:

```python
from pathlib import Path
from pydantic import BaseModel, SecretStr
from shijhon.catalog.plugin import Adapter, Context, Problem, Words


class Settings(BaseModel):  # the adapter's own [catalog] settings
    region: str = "us"
    token: SecretStr | None = None  # a SecretStr is a secret: never shown or logged
    token_file: Path | None = None


def build(settings: Settings, context: Context) -> ExampleCatalog:
    return ExampleCatalog(context.http(), settings)  # may raise ValueError


def problem(settings: Settings) -> Problem | None:  # what would keep build() from working
    if settings.token is None and settings.token_file is None:
        return Problem("token", "Set a token or a token file.", "is needed (or a token file).")
    return None


adapter = Adapter(
    label="Example Music",
    build=build,
    settings=Settings,
    words={
        "region": Words("Region", "The two-letter region.", short=True, max_length=2),
        "token": Words("Token"),
        "token_file": Words("Token file"),
    },
    one_choice=(("token", "token_file"),),  # the first one set is used; locked together
    problem=problem,
)
```

- Settings need defaults, must not use the names of Shijhon's own `[catalog]` settings,
  and are of types the configuration and the Catalog page can hold: `str`, `int`,
  `float`, `bool`, a `Literal` of strings, `SecretStr`, `Path` (each may be optional),
  `list[int]`, `dict[str, SecretStr]`.
- `problem()` says what is missing; the dashboard shows it and keeps incomplete settings
  from being saved.
- `bound`: settings that belong to the address another setting names
  (`{"service_headers": "service_url"}`). A value from the file or the environment is
  never sent to an address saved on the dashboard on another host, and a value saved on
  the dashboard goes only to the host its address had when it was saved. Declare a
  credential a `SecretStr`.
- `notice`: said on the Catalog page and at startup while the adapter is in use.
- `Words(…, choices="sources")` makes a text setting a choice among the add-ons.
- Messages - a `Problem`'s words, a validator's error, a `ValueError` from `build` - are
  shown and logged: never put a setting's value in them.
- A declaration that does not fit is not installed, and `shijhon catalogs` says why.

**The contract kit** is what every adapter runs in its own tests (pytest with anyio):

```python
import pytest
from shijhon.catalog import contract

pytestmark = pytest.mark.anyio  # with an anyio_backend fixture, as pytest's anyio plugin needs


def test_the_declaration() -> None:
    contract.check_declaration("example", adapter)


async def test_the_catalog() -> None:  # built over recorded answers, or live
    await contract.check_catalog(catalog, contract.Sample(search="a term that finds albums"))
```

It checks the declaration and asks the catalog for a search, an album, a song by ID and
ISRC, an artist with releases and top songs, any supported recommendations,
a cover and IDs it does not have. Check how the adapter reads its catalog
in its own tests, against its own recorded answers
(invented names if they are published).

**Running with an adapter** from source: `uv run --with-editable /path/to/the/adapter
shijhon --config … serve` (the same for `tools/devserver.py` and `pytest -m live`). In
tests, `plugin.register("name", adapter)`. In an image:
[deployment.md](deployment.md#catalog-adapters).

### Discovery adapters

A catalog can implement either async method below. Return a tuple of at most
`limit` items in the catalog's usual format, best match first. Omit the seed
and return an empty tuple when there are no matches.

- `similar_artists(artist_id, limit)` returns `CatalogArtist` items.
- `similar_songs(song_id, limit)` returns `CatalogTrack` items.

Catalog add-ons can offer the same [requests over HTTP](reference/add-on-protocol.md#recommendations).
To supply recommendations independently of the catalog, register an object
in your package's `pyproject.toml`.

```toml
[project.entry-points."shijhon.discovery"]
example = "example:adapter"
```

```python
from shijhon.playlists.related import Adapter


async def neighbors(http, artist, limit):
    response = await http.get("https://example.org/related", params={"artist": artist})
    response.raise_for_status()
    return response.json()["names"][:limit]


adapter = Adapter(similar_artists=neighbors)
```

You can also supply `similar_songs(http, artist, title, limit)` returning
`(artist, title)` pairs. Use the supplied public HTTP client and respect the
source's request limits. Shijhon closes the client after the mix's lookups.
Only [configured adapters](reference/playlists.md#candidates) run.

## Maintainer tasks

### A new Navidrome version

`-m canary` selects the suites a Navidrome upgrade must pass first: B (credentials), D
(tags), E (IDs), C (placeholder audio and adding releases), the entry contract
(`test_J_contract.py`), playlist publication (`test_R_playlists.py`), the harness's smoke
test and the individual tests marked `canary`:

```sh
SHIJHON_NAVIDROME_VERSION=<x.y.z> uv run pytest -m canary -n 3   # or =latest
```

A failure is a difference in Navidrome to look at before upgrading, not something to adapt
the tests to. `SHIJHON_NAVIDROME_BIN` points the harness at a local binary. The canary runs each suite on a fresh Navidrome, so it cannot see a
migration that changes existing IDs. Once it passes, update the version and pins:
`PINNED_VERSION` and `PINNED_SHA256` in `tests/harness/navidrome.py`, `TESTED_VERSION` in
`src/shijhon/navidrome/checks.py`, `PINNED_NAVIDROME` in `src/shijhon/dashboard/status.py`,
`testedNavidrome` in `nix/module.nix` (with `flake.lock`'s nixpkgs), and the image tag and
digest in `packaging/compose.yaml` and `packaging/compose.demo.yaml`. Update the CI cache
key in `.github/workflows/ci.yml` too. Find version references in the public guides and
code with:

```sh
rg -n '0\.65\.0' README.md .github packaging nix src tests docs
```

Check the version claims and source links in `README.md`, `docs/deployment.md`,
`docs/known-issues.md`, `docs/reference/advanced-deployment.md`,
`docs/reference/library-visibility.md` and `docs/music-imports.md`; recheck their
version-specific behavior before changing them.

### The scale runner

`tools/scale.py` writes synthetic catalog releases through Shijhon's own placeholder
engine, then records Navidrome's scan times, the latency of `search3`, `getAlbumList2` and
`getAlbum` through Shijhon and at Navidrome directly, and the sizes of the databases and
the placeholder folder:

```sh
uv run python tools/scale.py --storage /path/on/the/storage --count 20000
```

The storage folder must be outside every music library a Navidrome watches. Results go
to `var/scale/<time>-<count>/`. `--help` lists the options.

### A release and its image

A release's version is in `pyproject.toml`, `src/shijhon/__init__.py`, the image
`packaging/compose.yaml` pulls, the tag the quick starts check out (`README.md`,
`docs/quick-start.md`) and the NixOS guides' flake references (`docs/nixos.md`,
`docs/reference/nixos.md`). `tests/unit/test_release_version.py` checks that they agree.

Pushing the tag `v<version>` to the public repository runs
`.github/workflows/release.yml`. It checks that the tag, `pyproject.toml` and
`packaging/compose.yaml` name the same version, builds the Dockerfile for `linux/amd64` and
`linux/arm64`, and pushes the image to the GitHub container registry as
`ghcr.io/jasshl/shijhon:<version>`, and as `latest` unless the version is a pre-release
(anything other than digits and dots). The image carries the OCI labels and annotations
(source, version, revision, license) and a software bill of materials. Then the workflow
waits up to half an hour for the tag's GitHub release, made by hand, and attaches the
package lists to it. Run it again by hand (`workflow_dispatch`, with the tag) to rebuild a
release's image or to attach the lists later. The first push creates the package on the
registry; check once that its visibility is public.

### Publishing an image

[NOTICE](../NOTICE) says what is passed on with an image built from the Dockerfile,
including the one the project publishes, and how its source obligations are met:

- Shijhon's Corresponding Source is the public repository at the release's tag, with the
  Dockerfile and `uv.lock` the build follows. The license, NOTICE and the packages' license
  texts are in the image.
- The image lists what it holds in `/usr/share/doc/shijhon/`. `python-packages.txt` is
  `uv export --frozen --no-dev --no-emit-project`: every Python package at its exact
  version, with its files' hashes; `pip download --no-binary :all: --no-deps
  <name>==<version>` fetches one's source distribution from PyPI. `debian-packages.txt` is
  `dpkg-query -W` with each package's source package and version, whose sources are at
  `snapshot.debian.org`. With catalog adapters, `adapter-packages.txt` lists what they
  added.
- For the published image, the release workflow attaches `python-packages.txt`,
  `debian-packages-amd64.txt`, `debian-packages-arm64.txt` and `image-sources.txt` (the
  image's digest, the commit, the base image and where the sources are) to the GitHub
  release.

To read the lists of any image: `docker run --rm --entrypoint cat <image>
/usr/share/doc/shijhon/debian-packages.txt`.

# Contributing to Shijhon

Shijhon is a beta with a single maintainer. AI writes most of its code. Bug reports,
findings from real apps and patches are welcome, and so are questions before you start on
something large.

## Before you write code

- Use the [README](README.md) for the product overview and
  [docs/development.md](docs/development.md) for setup, tests and the source map.
- Look at [docs/known-issues.md](docs/known-issues.md) and
  [docs/reference/known-gaps.md](docs/reference/known-gaps.md): what you found may be
  recorded there.
- Discuss substantial changes to established product behavior before implementation.

## The rules that matter most

**1. Apps are built for a local Navidrome.** There, answers are stable and requests are
cheap and fast. Changes keep it that way:

- *Stable answers*: Navidrome's IDs and its metadata of owned music stay as they are, and
  an item looks the same from its first answer on.
- *Bounded catalog work*: a view waits for the catalog for a limited time, then
  answers without it. Work at add-ons happens on actions and plays, cached and paced.
- **No behavior depends on an app's name or user agent.** The client name is only a key
  for per-device state. A heuristic found with one app is a general rule, with settings,
  that falls back to plain Navidrome behavior. An app that does not get on with Shijhon
  is fixed through the OpenSubsonic specification and Navidrome parity, never by handling
  that app specially, and no document recommends one app over others.

**2. Navidrome stays the authority, unmodified.** Users, the library, IDs, playlists,
favorites, scrobbling and the metadata of owned music are Navidrome's. Shijhon does not
rewrite Navidrome's answers about owned items: it adds catalog data and serves the audio
of placeholder tracks. Two exceptions: a partly owned album that is shown complete carries
the complete album's song count and length; and a song whose file is below the listener's
minimum audio quality (each person's choice) plays the add-ons' audio of that recording
under its own ID, when they have it and it is not known to be below that minimum too - its
entry, favorites and plays stay Navidrome's. Credentials
are checked with Navidrome before Shijhon does any work for a request.

**3. Free and open music services only; other providers stay outside.** The core may
name and support free and openly licensed music services, such as Creative Commons
libraries and open music databases like MusicBrainz and ListenBrainz. It names no other
music service and has no code, comment, test or fixture for one, and it holds no default
credentials, tokens or token services. Support for any other catalog belongs in a catalog
adapter, a separate package
([docs/development.md](docs/development.md#writing-a-catalog-adapter)), and support for
any other audio source belongs in an add-on. General tools and services, such as VPNs, AI
services and operating-system tools, may be named wherever they help.

**4. Nothing private in the repository.** Fixtures use invented artists, titles, IDs and
ISRCs. No real catalog answers, raw or sanitized; no personal music, accounts or
listening history; no add-on addresses, credentials or tokens; no configuration from a
real installation. Logs and error messages never carry a credential, a token or a full
address: keep it that way in new code.

**5. Mature libraries before custom code.** A custom subsystem needs a reason.

**6. Library writes are the dangerous part.** Anything that writes into the library or
recovers such a write (the placeholder engine, fills, the cleanup, migrations) must leave
the folder, Shijhon's database and Navidrome in step when it is stopped at any point.
`tests/acceptance/test_R_stops.py` tests that: add to it.

## Tests

The tests run against a **real, disposable Navidrome** and synthetic audio. Nothing is
mocked where Navidrome's own behavior is the question.

```sh
uv sync
uv run pytest -n auto        # every default suite, in parallel
uv run ruff check . && uv run ruff format --check . && uv run mypy
```

- For routine changes, run focused tests and relevant lint/type checks. Run the full
  suite for library writes/recovery, migrations, authentication, audio routing,
  startup/shutdown, dependency changes or broad changes.
  [docs/development.md](docs/development.md#checks) describes machine-specific failures.
  Documentation-only changes need diff and link checks, not the application suite.
- Cover changed behavior with meaningful tests.
- **Server-side answers do not establish what an app does.** When client behavior
  changes, check the affected flows in a real app; one is enough
  ([docs/development.md](docs/development.md#checks-with-real-apps)). Say in your change
  which app you tried, and its version.
- A change to how Shijhon reads or follows Navidrome should pass the canary suite
  (`uv run pytest -m canary`).

## Sending a change

- One change per pull request, with the reason in its description. Update the documents
  that describe what you changed.
- A schema change is a new numbered migration in `src/shijhon/store/migrations/`; applied
  migrations are never edited in a way that changes what they do. Say in the change what
  a running installation has to do, and how to go back.
- Sign your commits off (`git commit -s`): it states that you wrote the change or may pass
  it on under the project's license (the
  [Developer Certificate of Origin](https://developercertificate.org/)).

## License

Shijhon is under the GNU Affero General Public License, version 3 or later
([LICENSE](LICENSE), [NOTICE](NOTICE)). Contributions are accepted under the same terms,
including the additional permission for catalog adapters.

## Security

Please report a security problem privately first - through the repository's private
vulnerability reporting ("Report a vulnerability" under its Security tab) - rather than in
a public issue.

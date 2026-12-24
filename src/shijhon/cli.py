"""Command line: ``shijhon serve``; ``shijhon matches`` lists the album matches (the albums
that need a look, the completed albums) from the database without changing it; ``shijhon cleanup``
lists what the cleanup of unused releases would take out now (read only);
``shijhon catalogs`` lists the installed catalog adapters;
``shijhon saved`` lists saved settings and removes chosen overrides;
``shijhon usage-export`` writes what the cleanup reads of Navidrome's database, for a
Shijhon that does not see that database itself; ``shijhon carry-over`` shows the catalog
albums carried over at the upgrade to schema 24, and ``--account NAME`` gives them to one
account's Your library (``collection/carryover.py``); ``shijhon navidrome-accounts``
creates Navidrome's first accounts in a new installation (``navidrome/accounts.py``);
``shijhon backup`` is the backup job, which writes backup sets of the whole installation,
and ``shijhon practice-restore`` restores one into a throwaway copy (``backups/``);
``shijhon check`` says whether apps can use the library through the running Shijhon
(``readiness.py``, read from its ``/health``).

``serve`` exits with ``RESTART_STATUS`` when the dashboard's "Restart Shijhon" stopped it:
whatever runs Shijhon starts it again (``Restart``)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import socket
import sqlite3
import sys
import time
import tomllib
from pathlib import Path
from threading import Timer
from typing import NoReturn

import anyio
import httpx
import uvicorn
from pydantic import ValidationError

from shijhon import __version__, cleanup
from shijhon.access import AccessDenied, AccessService, AccessUnavailable, Principal
from shijhon.app import create_app
from shijhon.backups import capture, job, practice, sets
from shijhon.catalog import plugin
from shijhon.collection import carryover
from shijhon.config import Settings, load_settings
from shijhon.dashboard.saved import clear_saved, effective_from_database, list_saved
from shijhon.fill.report import ReportError, report
from shijhon.health import BODY_LIMIT, HEALTH_PATH, Answer, finite, probe_url, read_answer
from shijhon.log import configure_logging
from shijhon.navidrome import accounts, export
from shijhon.navidrome.client import NavidromeService
from shijhon.navidrome.export import Snapshot
from shijhon.navidrome.usage import UsageSource, open_read_only
from shijhon.navidrome.usage import configured as usage_configured
from shijhon.store.db import latest_schema
from shijhon.views.real_audio import RealAudioAccounts

log = logging.getLogger(__name__)
# The exit status of a ``serve`` that the dashboard's "Restart Shijhon" stopped. Not 0: a
# supervisor that starts a service again only after a failure does so too. (1: a command
# failed; 2: the configuration is invalid; 3: the start failed.)
RESTART_STATUS = 75
# Seconds the requests under way get to end when the dashboard restarts Shijhon (a song
# that is playing is cut off then; new placeholders being written were waited for before).
RESTART_GRACE = 5
# Seconds the stop for a restart may take in all, from when the server is told to stop.
# After them the process ends as it is, with the same status: a kill, and what it leaves
# is put right by the next start.
RESTART_BOUND = 60.0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="shijhon")
    parser.add_argument("--config", type=Path, help="TOML configuration file")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve", help="run the proxy")
    matches = sub.add_parser(
        "matches", help="list the album matches: the albums that need a look, and the rest"
    )
    matches.add_argument(
        "--database", type=Path, help="the database (default: shijhon.sqlite3 in state_dir)"
    )
    matches.add_argument(
        "--all",
        action="store_true",
        help="also list completed albums, complete ones and those not completed",
    )
    unused = sub.add_parser(
        "cleanup",
        help="list the releases the cleanup would take out now, and those kept (read only)",
    )
    unused.add_argument(
        "--usage-export",
        type=Path,
        help="the usage export (default: [navidrome] usage_export_path; read only)",
    )
    unused.add_argument(
        "--navidrome-db",
        type=Path,
        help="or Navidrome's navidrome.db itself (default: [navidrome] database_path)",
    )
    unused.add_argument(
        "--database",
        type=Path,
        help="Shijhon's database (default: shijhon.sqlite3 in state_dir)",
    )
    saved = sub.add_parser(
        "saved", help="list the settings saved in the dashboard (secrets hidden), or clear them"
    )
    saved.add_argument(
        "--database", type=Path, help="the database (default: shijhon.sqlite3 in state_dir)"
    )
    saved.add_argument(
        "--clear",
        metavar="SECTION[.KEY]",
        action="append",
        help="remove saved values (the configuration's apply after a restart); repeatable",
    )
    sub.add_parser("catalogs", help="list the installed catalog adapters")
    carried = sub.add_parser(
        "carry-over",
        help="show the catalog albums carried over at the upgrade to schema 24, or give them"
        " to one account's Your library",
    )
    carried.add_argument(
        "--account",
        metavar="NAME",
        help="give them to this Navidrome account (its user name); again for the same"
        " account: nothing changes",
    )
    carried.add_argument(
        "--replace",
        action="store_true",
        help="with --account: also when another account has them (that account loses them)",
    )
    exported = sub.add_parser(
        "usage-export",
        help="write the usage export: what the cleanup reads of Navidrome's database (it"
        " reads no configuration)",
    )
    exported.add_argument(
        "--navidrome-db", type=Path, required=True, help="Navidrome's navidrome.db (read only)"
    )
    exported.add_argument("--out", type=Path, required=True, help="the export file to write")
    exported.add_argument(
        "--every",
        type=float,
        metavar="SECONDS",
        help="keep running: export now, every SECONDS, and whenever Shijhon asks"
        " (default: one export)",
    )
    made = sub.add_parser(
        "navidrome-accounts",
        help="create Navidrome's accounts for Shijhon: its service account ([navidrome] user,"
        " with a random password written to password_file when that file is missing) and"
        " your own; on a Navidrome that has accounts already, your admin account creates the"
        " service account; accounts Navidrome has already are kept",
    )
    made.add_argument(
        "--account",
        metavar="NAME",
        help="your own account, made an admin; on a Navidrome that has accounts, an admin there",
    )
    made.add_argument(
        "--account-password-file",
        type=Path,
        metavar="FILE",
        help="its password, used only to create that account or the service account",
    )
    made.add_argument(
        "--password-file-name",
        metavar="TEXT",
        help="how messages name the service account's password file (default: its path)",
    )
    made.add_argument(
        "--account-setting-name",
        metavar="TEXT",
        help="how messages name the setting of your account (default: the option)",
    )
    made.add_argument(
        "--account-password-setting-name",
        metavar="TEXT",
        help="how messages name the setting of its password file (default: the option)",
    )
    made.add_argument(
        "--wait",
        type=float,
        default=120.0,
        metavar="SECONDS",
        help="how long to wait for Navidrome to answer (default: 120)",
    )
    backed = sub.add_parser(
        "backup",
        help="the backup job: write a backup set - Shijhon's database, Navidrome's database and"
        " the placeholder folder as of one moment, checked - into a folder of its own; run"
        " beside Shijhon (its own container or service), with Shijhon's configuration",
    )
    backed.add_argument(
        "--navidrome-db", type=Path, required=True, help="Navidrome's navidrome.db (read only)"
    )
    backed.add_argument(
        "--to",
        type=Path,
        required=True,
        metavar="FOLDER",
        help="the backups folder: outside Shijhon's state, Navidrome's data and the music",
    )
    backed.add_argument(
        "--every-hours",
        type=float,
        metavar="HOURS",
        help="keep running: a set every HOURS after the last one that worked (default: one)",
    )
    backed.add_argument(
        "--keep",
        type=int,
        default=7,
        metavar="N",
        help="automatic sets kept, the newest (default 7); sets made by hand stay",
    )
    backed.add_argument(
        "--schedule",
        action="store_true",
        help="count this set as an automatic one (a timer's run), kept as --keep says",
    )
    practiced = sub.add_parser(
        "practice-restore",
        help="follow the restore steps with a backup set into a throwaway scratch copy and"
        " start a throwaway Navidrome on it, without touching the installation; exit status"
        " 0: completed, 3: checked the files only, 1: failed",
    )
    practiced.add_argument("set", type=Path, nargs="?", metavar="SET", help="the set's folder")
    practiced.add_argument(
        "--navidrome",
        type=Path,
        metavar="PROGRAM",
        help="the navidrome program (default: navidrome on the PATH)",
    )
    practiced.add_argument(
        "--work", type=Path, metavar="FOLDER", help="where the scratch folder goes"
    )
    practiced.add_argument(
        "--prepare",
        type=Path,
        metavar="SCRATCH",
        help="only install and check the set in SCRATCH (packaging/practice-restore.sh)",
    )
    practiced.add_argument(
        "--ask",
        type=Path,
        metavar="SCRATCH",
        help="only ask the throwaway Navidrome on SCRATCH, at --socket (the script's step)",
    )
    practiced.add_argument("--socket", type=Path, help="the throwaway Navidrome's socket")
    checked = sub.add_parser(
        "check",
        help="say whether apps can use the library through the running Shijhon, and what is"
        " not ready yet; exit status 0 when they can, 3 when not yet, 1 when Shijhon does not"
        " answer",
    )
    checked.add_argument(
        "--url",
        metavar="URL",
        help="Shijhon's address, as apps use it (default: [server] host and port of the"
        " configuration, or http://127.0.0.1:8765)",
    )
    checked.add_argument(
        "--wait",
        type=finite,
        default=0.0,
        metavar="SECONDS",
        help="ask again until apps can use the library, for at most SECONDS (default: once)",
    )
    sub.add_parser("version", help="print the version")
    args = parser.parse_args(argv)

    if args.command == "version":
        print(__version__)
        return
    if args.command == "catalogs":
        print(_catalogs())
        return
    if args.command == "usage-export":  # (reads no configuration: it holds secrets)
        if args.every is not None and args.every <= 0:
            parser.error("--every must be more than 0")
        status = export.run(
            args.navidrome_db, args.out, every=args.every or 0.0, once=args.every is None
        )
        if status:
            raise SystemExit(status)
        return
    if args.command == "navidrome-accounts":
        _navidrome_accounts(args)
        return
    if args.command == "check":
        raise SystemExit(_check(args))
    if args.command == "matches":
        configured = _settings(args.config)
        database = args.database or configured.database_path
        try:
            print(report(database, everything=args.all))
        except ReportError as exc:
            print(f"shijhon: {exc}", file=sys.stderr)
            raise SystemExit(1) from None
        return

    if args.command == "cleanup":
        _cleanup(args)
        return

    if args.command == "carry-over":
        _carry_over(args)
        return

    if args.command == "backup":
        _backup(args)
        return

    if args.command == "practice-restore":
        _practice(args, parser)
        return

    if args.command == "saved":
        database = args.database or _settings(args.config).database_path
        try:
            if args.clear:
                print(f"removed: {clear_saved(database, args.clear)} saved value(s)")
            else:
                print(list_saved(database))
        except (OSError, sqlite3.Error) as exc:
            print(f"shijhon: {exc}", file=sys.stderr)
            raise SystemExit(1) from None
        return

    settings = _settings(args.config)
    configure_logging(settings.log_level, settings.log_debug)
    serve(settings, config=args.config)


class Restart:
    """The dashboard's "Restart Shijhon" (``ShijhonApp.restarter``): the server is told to
    stop as a stop signal tells it - no new connections, the application closed in order -
    with a few seconds for the requests under way (a song that is playing is cut off
    then). ``serve`` then exits with ``RESTART_STATUS``, and whatever runs Shijhon starts
    it again. A stop that does not end within ``RESTART_BOUND`` is ended by a timer: the
    process exits as it is. A stop signal is a stop, before and after: no restart is
    begun while the server is stopping, and neither the status nor the timer is a
    restart's once a stop signal came."""

    def __init__(self, server: uvicorn.Server) -> None:
        self.server = server
        self.requested = False

    def stopping(self) -> bool:
        """Whether the server has been told to stop already."""
        return bool(self.server.should_exit)

    def stopped(self) -> bool:
        """Whether a stop signal came (the server's own note of the signals it took)."""
        return bool(getattr(self.server, "_captured_signals", ()))

    def __call__(self) -> bool:
        """Tell the server to stop for a restart. False: it is stopping already, and
        nothing is begun."""
        if self.stopping():
            return False
        bound = Timer(RESTART_BOUND, self._overdue)
        bound.daemon = True  # (it never keeps the process from ending)
        bound.start()  # (first: where no thread can be started, nothing has been begun)
        self.requested = True
        # Only this stop is bounded here (a stop signal's has its supervisor's own bound).
        self.server.config.timeout_graceful_shutdown = RESTART_GRACE
        self.server.should_exit = True
        return True

    def _overdue(self) -> None:
        """The stop did not end in time: the process ends as it is - unless a stop signal
        came meanwhile: that stop is bounded by whoever sent it."""
        if not self.stopped():
            os._exit(RESTART_STATUS)


def started_again(settings: Settings, pid: int | None = None) -> bool:
    """Whether Shijhon is taken to be started again when it exits - only then is the
    restart offered: it runs as the first process of a container (whose restart policy is
    to do it: the shipped Compose file has one; without one the container stays stopped),
    or the configuration says that a supervisor does (``[server]
    restart_by_supervisor``)."""
    return (os.getpid() if pid is None else pid) == 1 or settings.server.restart_by_supervisor


def restart_problem(config: Path | None, running: Settings) -> str | None:
    """Why a restart would not bring Shijhon back where it is - asked before anything is
    stopped. The configuration is read as the next start reads it (the file as it is now,
    the same environment); None: nothing in it stands against the start. The reason is
    shown on the dashboard and logged: it names the settings, never what they hold."""
    try:
        fresh = load_settings(config)
    except ValidationError as exc:
        return "the configuration has an error - " + "; ".join(_problems(exc, own=False))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        return f"the configuration file cannot be read ({type(exc).__name__})"
    if fresh.navidrome.library_path is None:
        return "the configuration names no library folder (navidrome.library_path)"
    was, now = running.server, fresh.server
    if (was.host, was.port) != (now.host, now.port):
        return (
            "the configuration now names another address or port for Shijhon than the one"
            " it answers at ([server] host, port)"
        )
    return None


def final_status(
    *,
    started: bool,
    should_reload: bool,
    workers: int,
    restart_requested: bool,
    stop_captured: bool,
) -> int | None:
    """The status ``serve`` exits with once the server has returned; None: it returns as
    ``uvicorn.run`` does. 3 where ``uvicorn.run`` exits with 3 - the server never started
    (said in the log), under exactly its condition: not reloading, and one worker (an
    interrupt before the start with ``WEB_CONCURRENCY`` 0 or below ends quietly there, so
    here too). ``RESTART_STATUS`` after the dashboard's restart - unless a stop signal
    came meanwhile: that is a stop (as the first process of a container, where a signal's
    default action does not end the process, ``serve`` just returns)."""
    if not started and not should_reload and workers == 1:
        return 3
    if restart_requested and not stop_captured:
        return RESTART_STATUS
    return None


def serve(settings: Settings, *, config: Path | None = None) -> None:
    """Run the proxy until it is stopped, as ``uvicorn.run`` does. ``config``: the
    configuration file the settings were read from (read again before a restart)."""
    app = create_app(settings)
    configured = uvicorn.Config(
        app,
        host=settings.server.host,
        port=settings.server.port,
        log_config=None,
        access_log=False,  # it would print credentials; Shijhon logs its own access lines
        server_header=False,
        date_header=False,  # Navidrome's Date header is passed through
        # The client's address is Shijhon's own reading of forwarding headers, from
        # [server] trusted_proxies only (proxy/forwarding.py): not uvicorn's.
        proxy_headers=False,
        # A failure of the app's lifespan (startup, background work) is an error in the log,
        # not "lifespan unsupported" at INFO with the background work silently gone.
        lifespan="on",
    )
    if configured.reload or configured.workers > 1:  # (WEB_CONCURRENCY: as uvicorn.run)
        logging.getLogger("uvicorn.error").warning(
            "You must pass the application as an import string to enable 'reload' or 'workers'."
        )
        raise SystemExit(3)
    server = Server(configured)
    restart = Restart(server)
    if started_again(settings):
        app.restarter = restart
        app.stopping = restart.stopping
        app.restart_check = lambda: restart_problem(config, settings)
    with contextlib.suppress(KeyboardInterrupt):
        server.run()
    status = final_status(
        started=server.started,
        should_reload=configured.should_reload,
        workers=configured.workers,
        restart_requested=restart.requested,
        stop_captured=restart.stopped(),
    )
    if server.notify_failed:
        raise SystemExit(NOTIFY_FAILED)
    if status == RESTART_STATUS:
        log.info(
            "restart: exiting with status %d at the dashboard's request; whatever runs"
            " Shijhon starts it again",
            RESTART_STATUS,
        )
    if status is not None:
        raise SystemExit(status)


def _backup(args: argparse.Namespace) -> None:
    """The backup job: one set, or a set every ``--every-hours``."""
    settings = _settings(args.config)
    configure_logging(settings.log_level, settings.log_debug)
    os.umask(0o077)  # (everything the job makes is its own alone, from its creation)
    if args.every_hours is not None:
        if args.every_hours <= 0:
            _refuse("--every-hours must be more than 0")
        job.run_every(
            settings, args.navidrome_db, args.to, every_hours=args.every_hours,
            keep=args.keep, configuration=args.config,
        )  # fmt: skip
        return
    try:
        made = job.run_once(
            settings,
            args.navidrome_db,
            args.to,
            configuration=args.config,
            trigger=sets.SCHEDULED if args.schedule else sets.MANUAL,
            keep=args.keep,
        )
    except capture.BackupFailed as exc:
        _refuse(f"no backup was made: {exc}")
    print("\n".join(job.said(made)))


def _practice(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    """``practice-restore``: exit status 0 completed, 3 checked the files only, 1 failed."""
    if args.ask is not None:
        if args.socket is None:
            parser.error("--ask needs --socket")
        result = practice.Practice(outcome=practice.FILES_ONLY)
        try:
            with practice.client_at(args.socket) as client:
                practice.ask(client, args.ask, result)
        except (OSError, practice.PracticeError, KeyError, ValueError) as exc:
            result.problems.append(f"the throwaway Navidrome: {exc}")
        practice.finish(result)
    elif args.set is None:
        parser.error("name the backup set")
    elif args.prepare is not None:
        result = practice.prepare(args.set, args.prepare)
    else:
        result = practice.practice(
            args.set, navidrome=practice.find_navidrome(args.navidrome), work=args.work
        )
    print("\n".join(practice.lines(result)))
    raise SystemExit({practice.COMPLETED: 0, practice.FILES_ONLY: 3}.get(result.outcome, 1))


def _catalogs() -> str:
    """The catalog adapters this installation has (``[catalog] kind``), one a line."""
    found = plugin.installed()
    lines = [f"{kind}: {adapter.label}" for kind, adapter in sorted(found.items())]
    lines += [f"{kind}: could not be loaded ({why})" for kind, why in sorted(plugin.broken())]
    return "\n".join(lines) or "no catalog adapter is installed"


def _usage_source(args: argparse.Namespace, configured: Settings) -> UsageSource:
    """Where a command reads who uses what: as given, else as configured."""
    if args.usage_export is not None and args.navidrome_db is not None:
        print("shijhon: --usage-export or --navidrome-db, not both", file=sys.stderr)
        raise SystemExit(2)
    if args.usage_export is not None or args.navidrome_db is not None:
        source = usage_configured(args.usage_export, args.navidrome_db)
    else:
        nd = configured.navidrome
        source = usage_configured(nd.usage_export_path, nd.database_path)
    if source is None:
        print(
            "shijhon: --usage-export (or [navidrome] usage_export_path), or --navidrome-db"
            " (or [navidrome] database_path), is needed",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return source


def _snapshot_line(source: UsageSource, snapshot: Snapshot) -> str:
    if not source.export:
        return ""
    made = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(snapshot.at))
    return f"(who uses what: the usage export of {made})"


def _cleanup(args: argparse.Namespace) -> None:
    """The cleanup's dry run, whatever its mode: from both databases, read only (also while
    Shijhon runs). From the usage export: the one there now."""
    configured = _settings(args.config)
    database = args.database or configured.database_path
    source = _usage_source(args, configured)
    try:
        settings = effective_from_database(configured, database)
        shijhon = open_read_only(database)
    except (OSError, sqlite3.Error) as exc:
        print(f"shijhon: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    try:
        navidrome, snapshot = source.open()
    except (OSError, sqlite3.Error) as exc:
        shijhon.close()
        print(f"shijhon: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    rules = settings.cleanup
    try:
        found = cleanup.listing(
            shijhon,
            navidrome,
            now=time.time(),
            unused_days=rules.unused_days,
            catalog_albums=rules.catalog_albums,
            # Fills are taken out only where Shijhon fills albums (their albums' matches).
            fills=rules.fills and settings.fill.enabled and settings.catalog.kind != "none",
        )
    except sqlite3.Error as exc:
        print(f"shijhon: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    finally:
        shijhon.close()
        navidrome.close()
    print(cleanup.report(found, mode=rules.mode, unused_days=rules.unused_days))
    if line := _snapshot_line(source, snapshot):
        print(line)
    if found.refused:
        raise SystemExit(1)


def _carry_over(args: argparse.Namespace) -> None:
    """``carry-over``: the carried-over albums as they are; with ``--account``, given to
    that account. Writes only Shijhon's database, in one short transaction: also beside
    the running service. Its database must have been upgraded by this Shijhon's start."""
    if args.replace and args.account is None:
        print("shijhon: --replace goes with --account", file=sys.stderr)
        raise SystemExit(2)
    name = (args.account or "").strip()
    if args.account is not None and not name:
        print("shijhon: --account needs a Navidrome user name", file=sys.stderr)
        raise SystemExit(2)
    settings = _settings(args.config)
    conn = _carry_over_database(settings.database_path)
    try:
        found = carryover.state(conn)
        if not name or not found.albums:
            print(_carried(found) + (" - nothing to give" if name else ""))
            return
        real_audio = RealAudioAccounts(settings.placeholders.real_audio_accounts)
        if real_audio.named(name):
            _refuse(f"{_shown(name)} gets real audio only ([placeholders] real_audio_accounts)")
        principal = anyio.run(_account, settings, name)
        if real_audio.named(principal.username):
            _refuse(
                f"{_shown(principal.username)} gets real audio only ([placeholders]"
                " real_audio_accounts)"
            )
        if not principal.can_access(settings.navidrome.library_id):
            _refuse(
                f"{_shown(principal.username)} has no access to the library Shijhon serves"
                f" ([navidrome] library_id {settings.navidrome.library_id})"
            )
        try:
            given = carryover.give(
                conn,
                principal.user_id,
                principal.username,
                str(settings.navidrome.library_id),
                replace=args.replace,
            )
        except carryover.GivenAlready as exc:
            _refuse(
                f"the carried-over albums were given to {_given_to(exc.owner)}; --replace"
                f" gives them to {_shown(principal.username)} instead"
            )
    except sqlite3.Error as exc:
        print(f"shijhon: {settings.database_path}: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    finally:
        conn.close()
    owner = given.carried.owner
    assert owner is not None
    if not given.changed:
        print(f"already given to {_given_to(owner)}: {_sizes(given.carried)}; nothing changed")
        return
    configure_logging(settings.log_level, settings.log_debug)
    log.info(
        "carry-over: %d album(s) given to Your library of user ID %s%s",
        given.carried.albums,
        _shown(owner.user_id),
        f", taken from user ID {_shown(given.previous.user_id)}" if given.previous else "",
    )
    print(
        f"given: {_sizes(given.carried)} to {_shown(owner.username)} (user ID"
        f" {_shown(owner.user_id)}), now in Your library"
        + (f"; taken from {_given_to(given.previous)}" if given.previous else "")
    )


def _carry_over_database(database: Path) -> sqlite3.Connection:
    """Shijhon's database, upgraded already (never by this command: the service upgrades
    it at its start), in autocommit mode."""
    if not database.is_file():
        _refuse(f"no database at {database} (start Shijhon once first)")
    try:
        conn = sqlite3.connect(database, isolation_level=None, timeout=30.0)
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    except sqlite3.Error as exc:
        print(f"shijhon: {database}: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    latest = latest_schema()
    if version != latest:
        conn.close()
        _refuse(
            f"{database} is at schema {version}, this Shijhon's is {latest}"
            + (" (start this Shijhon once first)" if version < latest else "")
        )
    return conn


async def _account(settings: Settings, name: str) -> Principal:
    """The Navidrome account of a user name, as the service account reads it (Navidrome
    compares names without case)."""
    nd = settings.navidrome
    navidrome = NavidromeService(
        nd.url,
        nd.user,
        nd.service_password(),
        client_name=nd.client_name,
        library_id=nd.library_id,
        timeout=nd.timeout_seconds,
        socket=nd.socket,
    )
    try:
        return await AccessService(navidrome).verify(name)
    except AccessDenied:
        _refuse(f"Navidrome has no account named {_shown(name)}")
    except AccessUnavailable:
        _refuse(
            f"Navidrome did not say who {_shown(name)} is (is it reachable, and is [navidrome]"
            " user an admin?)"
        )
    finally:
        await navidrome.aclose()
    raise AssertionError("unreachable")


def _carried(found: carryover.CarryOver) -> str:
    if not found.albums:
        return "carried over at the upgrade: no album (none is in the library)"
    if found.owner is None:
        return (
            f"carried over at the upgrade: {_sizes(found)}, in no account's library"
            " (--account NAME gives them to one account's Your library)"
        )
    return f"carried over at the upgrade: {_sizes(found)}, given to {_given_to(found.owner)}"


def _sizes(found: carryover.CarryOver) -> str:
    return f"{found.albums} album(s), {found.songs} song(s)"


def _given_to(owner: carryover.Owner) -> str:
    at = time.strftime("%Y-%m-%d %H:%M", time.localtime(owner.given_at))
    return f"{_shown(owner.username)} (user ID {_shown(owner.user_id)}) on {at}"


def _shown(text: str) -> str:
    """A name or ID as printed: control characters replaced, at most 64 characters."""
    return "".join(ch if ch.isprintable() else "?" for ch in text)[:64]


# ``check``'s exit statuses besides 0 (ready) and 2 (the configuration has an error).
NOT_ANSWERING = 1
NOT_READY = 3


def _check_url(args: argparse.Namespace) -> str:
    """Where ``check`` asks: ``--url`` (Shijhon's address, as apps use it) with the health
    path, else ``health.probe_url`` of the configuration, else of the default settings."""
    if args.url:
        return str(args.url).rstrip("/") + HEALTH_PATH
    if args.config is not None:
        server = _settings(args.config).server
    else:
        try:
            server = load_settings(None).server
        except (ValidationError, OSError, ValueError):
            server = Settings.model_construct().server
    return probe_url(server)


# Seconds one request of ``check`` may take (a cold answer can take a few; the service's
# own check is bounded at 5).
CHECK_TIMEOUT = 10.0


def _fetch(url: str, timeout: float) -> tuple[int, bytes | None]:
    """One GET: its status and body, None for a body longer than a health answer."""
    with httpx.stream("GET", url, timeout=timeout, follow_redirects=False) as response:
        body = b""
        for chunk in response.iter_bytes():
            body += chunk
            if len(body) > BODY_LIMIT:
                return response.status_code, None
        return response.status_code, body


def _ask(url: str, timeout: float) -> tuple[Answer | None, str]:
    """One request: the answer read (None: none came), or why none came."""
    try:
        status, raw = _fetch(url, timeout)
    except httpx.HTTPError as exc:
        return None, type(exc).__name__
    try:
        body = json.loads(raw) if raw is not None else None
    except ValueError:
        body = None
    return read_answer(status, body), f"HTTP {status}"


def _check(args: argparse.Namespace) -> int:
    """``check``: Shijhon's health answer, in words (``Report.lines``). Once, with the
    usual timeout; with ``--wait``, asked again until it is ready, each request started
    only while time is left and bounded by it."""
    url = _check_url(args)
    deadline = time.monotonic() + args.wait
    answer: Answer | None = None
    why = ""
    while True:
        left = deadline - time.monotonic()
        timeout = CHECK_TIMEOUT if not args.wait else min(CHECK_TIMEOUT, max(left, 0.05))
        answer, why = _ask(url, timeout)
        if (answer is not None and answer.kind == "ready") or not args.wait:
            break
        left = deadline - time.monotonic()
        if left <= 0:
            break
        time.sleep(min(2.0, left))
        if deadline - time.monotonic() <= 0:
            break
    if answer is None:
        print(f"Shijhon does not answer at {url} ({why}).")
        print("Check that it is running, and its log. Give its address with --url when it is")
        print("another one.")
        return NOT_ANSWERING
    if answer.kind == "foreign":
        print(f"Something answers at {url} ({why}), but not with Shijhon's health answer:")
        print("a reverse proxy's error page, or another service. Check the address (--url),")
        print("and that Shijhon runs behind it.")
        return NOT_ANSWERING
    if answer.kind == "starting":
        print("Not ready: Shijhon is starting.")
        print("Next: wait a moment; --wait SECONDS asks again until it is ready.")
        return NOT_READY
    assert answer.report is not None
    print("\n".join(answer.report.lines()))
    return 0 if answer.report.ready else NOT_READY


# Tries to tell systemd that Shijhon answers, and the pause before each next one (about 3 s
# in all): then the start fails rather than stay "activating" with no limit.
NOTIFY_PAUSES = (0.1, 0.2, 0.4, 0.8, 1.5)
# The exit status when systemd could not be told (1: a command failed).
NOTIFY_FAILED = 1


def _notify_socket() -> socket.socket:
    return socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)


def notify_ready() -> bool | None:
    """Tell systemd that Shijhon answers (``Type=notify``: until then the service is
    "activating"), without blocking. None: no service manager asks (``NOTIFY_SOCKET``);
    False: it could not be told now."""
    address = os.environ.get("NOTIFY_SOCKET", "")
    if not address:
        return None
    if address.startswith("@"):  # an abstract socket
        address = "\0" + address[1:]
    try:
        with _notify_socket() as sock:
            # Never blocking the server's loop: a full queue at systemd's end is a try that
            # failed (BlockingIOError), tried again after a pause.
            sock.setblocking(False)
            sock.connect(address)
            sock.send(b"READY=1")
    except OSError as exc:
        log.debug("telling the service manager failed: %s", exc.strerror or type(exc).__name__)
        return False
    return True


class Server(uvicorn.Server):
    """uvicorn's server, which tells a service manager once it answers. When that cannot be
    done - tried again for a few seconds - the start fails (the server stops, ``serve``
    exits with ``NOTIFY_FAILED``) rather than leave the unit activating with no limit (its
    start has none, for long database upgrades): systemd then says the start failed, and
    starts it again (``Restart=on-failure``)."""

    notify_failed = False

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        if not self.started or self.should_exit:
            return
        told = notify_ready()
        for pause in NOTIFY_PAUSES if told is False else ():
            await asyncio.sleep(pause)
            if (told := notify_ready()) is not False:
                break
        if told is False:
            log.error(
                "systemd could not be told that Shijhon answers (NOTIFY_SOCKET): stopping, so"
                " that the start fails rather than stay pending"
            )
            self.notify_failed = True
            self.should_exit = True


def _refuse(message: str) -> NoReturn:
    """A command's refusal: nothing was changed."""
    print(f"shijhon: {message}: nothing done", file=sys.stderr)
    raise SystemExit(1)


def _navidrome_accounts(args: argparse.Namespace) -> None:
    navidrome = _settings(args.config).navidrome
    if not navidrome.user or navidrome.password_file is None:
        print("shijhon: [navidrome] user and password_file are needed", file=sys.stderr)
        raise SystemExit(2)
    default = accounts.Names()
    names = accounts.Names(
        password_file=args.password_file_name,
        account=args.account_setting_name or default.account,
        account_password=args.account_password_setting_name or default.account_password,
    )
    # Exit status 1: Navidrome did not answer as it should (starting again may help);
    # 2: what needs changing first.
    try:
        accounts.ensure(
            navidrome.url,
            navidrome.user,
            navidrome.password_file,
            socket=navidrome.socket,
            account=args.account,
            account_password_file=args.account_password_file,
            wait=args.wait,
            names=names,
        )
    except accounts.Unsettled as exc:
        print(f"shijhon: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    except accounts.AccountsError as exc:
        print(f"shijhon: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    except OSError as exc:
        print(f"shijhon: {exc.strerror or type(exc).__name__}", file=sys.stderr)
        raise SystemExit(2) from None


def _settings(config: Path | None) -> Settings:
    try:
        return load_settings(config)
    except ValidationError as exc:
        for problem in _problems(exc):
            if problem.startswith("in "):
                print(f"shijhon: configuration error {problem}", file=sys.stderr)
            else:
                print(f"shijhon: configuration error: {problem}", file=sys.stderr)
        raise SystemExit(2) from None
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        print(
            "shijhon: configuration error: the configuration file cannot be read"
            f" ({type(exc).__name__})",
            file=sys.stderr,
        )
        raise SystemExit(2) from None


def _problems(exc: ValidationError, *, own: bool = True) -> list[str]:
    """One line per problem of the configuration: "in <where>: <what>", or what alone.
    ``own`` off: nothing a configuration could hold - not the words of Shijhon's own
    checks, which may quote a value, and of where only the section and the setting (below
    them a name can be the configuration's own: a key of a table), or the section alone
    for a setting that does not exist."""
    lines = []
    for error in exc.errors(include_input=False):
        parts = [str(part) for part in error["loc"]]
        where = ".".join(parts if own else parts[:2])
        message = str(error["msg"]).removeprefix("Value error, ")
        if not own and error["type"] in ("value_error", "assertion_error"):
            message = "not accepted (a start says why)"
        if error["type"] == "extra_forbidden":
            if own:  # (a start names it: a setting removed in an upgrade, say)
                message = "a setting that does not exist (remove it from the configuration)"
            else:  # (the name is the file's own)
                where, message = ".".join(parts[:-1][:1]), "a setting that does not exist"
        if line := f"in {where}: {message}" if where else message:
            lines.append(line)
    return lines if own else list(dict.fromkeys(lines))

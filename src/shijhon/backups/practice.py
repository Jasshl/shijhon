"""A practice restore: the documented restore steps, followed into a throwaway scratch
copy, before anyone touches the installation.

1. The set is checked: every file against the manifest, both databases with SQLite's
   integrity check, every path in it inside it and reached without a link.
2. Its parts are installed in a scratch folder as a restore installs them: Shijhon's
   database in a state folder, Navidrome's in a data folder, the placeholder files (with
   their modification times) in a music folder under the placeholder folder's name.
3. Shijhon's database there is opened and migrated, as Shijhon's start would.
4. Shijhon's records, the placeholder folder and Navidrome's database are checked against
   each other (``lineup``).
5. A throwaway Navidrome is started on the scratch copy - with the navidrome program
   (NixOS, a source checkout), or in Docker as a one-off container from the matching
   Navidrome image with scratch-only volumes and no network (``packaging/practice-restore.sh``)
   - with its scanner and external services off. It listens on a Unix socket in the
   scratch folder (on Linux; elsewhere on a loopback port), and trusts a reverse proxy's
   user header from there alone, so that the practice asks as each account itself, without
   any password: a favorite as the account whose favorite it is, a playlist as its owner
   (its songs in their order), and a catalog placeholder's audio (byte for byte the set's).
   One of your own songs is asked about too, by its metadata: your music is not in a set.

Without a Navidrome that can be started, the result is "checked the files only", never a
completed practice restore. Nothing of the installation is read but the set, and nothing
is written outside the scratch folder; the all-in-one command removes it at the end.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx

from shijhon.backups import lineup, sets
from shijhon.store.db import latest_schema, prepare_database

PRACTICE = "practice.json"
STATE, DATA, MUSIC = "state", "navidrome", "music"
SOCKET = "nd.sock"
START_SECONDS = 90.0
COMPLETED, FILES_ONLY, FAILED = "completed", "files only", "failed"
# The throwaway Navidrome: nothing scans, nothing reaches out; a user header trusted from
# its own socket (or loopback) alone.
QUIET = {
    "ND_LOGLEVEL": "error",
    "ND_ENABLEINSIGHTSCOLLECTOR": "false",
    "ND_ENABLEEXTERNALSERVICES": "false",
    "ND_ENABLEARTWORKPRECACHE": "false",
    "ND_ENABLEGRAVATAR": "false",
    "ND_PLUGINS_ENABLED": "false",
    "ND_SCANNER_SCHEDULE": "0",
    "ND_SCANNER_SCANONSTARTUP": "false",
    "ND_SCANNER_WATCHERWAIT": "0",
    "ND_ENABLESHARING": "false",
    "ND_JELLYFIN_ENABLED": "false",
    "ND_JUKEBOX_ENABLED": "false",
    "ND_BACKUP_SCHEDULE": "",
    "ND_AUTHREQUESTLIMIT": "0",
    "ND_EXTAUTH_USERHEADER": "Remote-User",
}
# Of the environment, only what Navidrome needs to read its own database.
PASSED = ("ND_PASSWORDENCRYPTIONKEY",)


@dataclass
class Practice:
    outcome: str = FAILED
    checked: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    differences: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def find_navidrome(given: Path | None) -> Path | None:
    if given is not None:
        return given
    found = shutil.which("navidrome")
    return Path(found) if found else None


def _install(folder: Path, manifest: sets.Manifest, scratch: Path) -> None:
    """Step 2: the set's parts where a restore puts them, in the scratch folder."""
    (scratch / STATE).mkdir(mode=0o700)
    (scratch / DATA).mkdir(mode=0o700)
    placeholders = scratch / MUSIC / manifest.placeholder_folder
    placeholders.mkdir(parents=True, mode=0o700)
    for entry in manifest.files:
        if entry.path == sets.SHIJHON_DATABASE:
            target = scratch / STATE / sets.SHIJHON_DATABASE
        elif entry.path == sets.NAVIDROME_DATABASE:
            target = scratch / DATA / "navidrome.db"
        elif entry.path == sets.CONFIGURATION:
            target = scratch / STATE / sets.CONFIGURATION
        else:
            relative = entry.path.removeprefix(sets.PLACEHOLDERS + "/")
            target = sets.safe_path(placeholders, relative)
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = sets.open_file(folder, entry.path)
        try:
            out = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            try:
                while chunk := os.read(fd, sets.CHUNK):
                    view = memoryview(chunk)
                    while view:
                        view = view[os.write(out, view) :]
            finally:
                os.close(out)
        finally:
            os.close(fd)
        if entry.mtime_ns:
            os.utime(target, ns=(entry.mtime_ns, entry.mtime_ns))


def prepare(folder: Path, scratch: Path) -> Practice:
    """Steps 1 to 4 into the empty (or new) folder ``scratch``; the samples for step 5
    are written to ``practice.json`` there."""
    result = Practice()
    try:
        manifest, wrong = sets.check(folder)
    except sets.SetError as exc:
        result.problems.append(str(exc))
        return result
    if wrong:
        result.problems += [f"the set differs from its manifest: {line}" for line in wrong]
        return result
    result.checked.append(
        f"all {len(manifest.files)} files match the manifest; both databases pass SQLite's"
        " integrity check"
    )
    scratch.mkdir(mode=0o700, exist_ok=True)
    if any(scratch.iterdir()):
        result.problems.append(f"the scratch folder {scratch} is not empty")
        return result
    try:
        _install(folder, manifest, scratch)
    except (OSError, sets.SetError) as exc:
        result.problems.append(f"the set could not be installed in the scratch folder ({exc})")
        return result
    try:
        isolate_libraries(scratch, manifest.library_id)
    except (sqlite3.Error, PracticeError, OSError) as exc:
        result.problems.append(f"Navidrome's libraries could not be pointed at the copy ({exc})")
        return result
    result.checked.append(
        "installed in the scratch folder as a restore installs it; Navidrome's libraries"
        " point into the scratch folder only"
    )
    database = scratch / STATE / sets.SHIJHON_DATABASE
    try:
        prepare_database(database, snapshot=False)
    except Exception as exc:
        result.problems.append(f"Shijhon's database could not be opened and migrated ({exc})")
        return result
    result.checked.append(
        f"Shijhon's database opened and migrated from schema {manifest.schema} to {latest_schema()}"
        if manifest.schema != latest_schema()
        else f"Shijhon's database opened at schema {manifest.schema}, this Shijhon's"
    )
    try:
        found = lineup.check(
            database,
            scratch / DATA / "navidrome.db",
            scratch / MUSIC / manifest.placeholder_folder,
            placeholder_folder=manifest.placeholder_folder,
            library_id=manifest.library_id,
        )
    except sqlite3.Error as exc:
        result.problems.append(
            f"the databases are not ones this Shijhon can read ({exc}): use the Shijhon and"
            " Navidrome versions the set was made with"
        )
        return result
    result.checked += found.checked
    result.problems += found.problems
    result.differences += found.differences
    expected = None
    if found.placeholder is not None:
        entry = manifest.entry(
            sets.PLACEHOLDERS
            + "/"
            + found.placeholder[1].removeprefix(manifest.placeholder_folder + "/")
        )
        expected = [entry.size, entry.sha256] if entry is not None else None
    samples = {
        "placeholder": list(found.placeholder) if found.placeholder else None,
        "audio": expected,
        "favorite": asdict(found.favorite) if found.favorite else None,
        "playlist": asdict(found.playlist) if found.playlist else None,
        "owned": list(found.owned) if found.owned else None,
        "reader": found.reader,
        "placeholders": found.placeholders,
        "long_playlists": found.long_playlists,
        "library_id": manifest.library_id,
    }
    (scratch / PRACTICE).write_text(json.dumps(samples))
    result.outcome = FILES_ONLY if not result.problems else FAILED
    return result


class PracticeError(RuntimeError):
    pass


def _socket_folder() -> Path:
    """A short folder for the socket (a socket's path is limited to about 100 characters)."""
    base = Path(tempfile.gettempdir())
    if len(str(base)) > 60:
        base = Path("/tmp")  # noqa: S108 - a private folder made in it, the socket alone
    return Path(tempfile.mkdtemp(prefix="shijhon-practice-", dir=base))


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


# Navidrome trusts its user header from a Unix socket's peer on Linux alone (elsewhere the
# peer has no address it can match). Development and tests on another system may let it
# trust loopback instead, for the practice's short life: never an installation.
LOOPBACK = "SHIJHON_PRACTICE_LOOPBACK"


def can_start() -> str:
    """Why no throwaway Navidrome can be started here ("" when one can)."""
    if sys.platform == "linux" or os.environ.get(LOOPBACK) == "1":
        return ""
    return (
        "a throwaway Navidrome is started on Linux only (it trusts its user header from its"
        " own socket alone there): run the practice on the server, or in Docker with"
        " packaging/practice-restore.sh"
    )


def isolate_libraries(scratch: Path, library_id: int) -> None:
    """Navidrome's libraries in the scratch copy point into the scratch folder only: the
    set's library at the scratch music folder, every other one at an empty folder of its
    own - never at the original music. Read back to be sure."""
    database = scratch / DATA / "navidrome.db"
    conn = sqlite3.connect(database)
    try:
        ids = [int(r[0]) for r in conn.execute("SELECT id FROM library")]
        for other in ids:
            if other == library_id:
                path = scratch / MUSIC
            else:
                path = scratch / "empty" / str(other)
                path.mkdir(parents=True, exist_ok=True, mode=0o700)
            conn.execute("UPDATE library SET path = ? WHERE id = ?", [str(path), other])
        conn.commit()
        for row in conn.execute("SELECT id, path FROM library"):
            if not Path(str(row[1])).is_relative_to(scratch):
                raise PracticeError(f"library {row[0]} still points outside the scratch copy")
        if library_id not in ids:
            raise PracticeError(f"Navidrome's copy has no library {library_id}")
    finally:
        conn.close()


@contextlib.contextmanager
def navidrome_on(binary: Path, scratch: Path) -> Any:
    """A throwaway Navidrome on the scratch copy, stopped at the end - and with the
    practice, however it ends (``tether``): yields a client."""
    sockets = _socket_folder() if sys.platform == "linux" else None
    port = 0 if sockets else _free_port()
    env = {k: v for k, v in os.environ.items() if not k.startswith("ND_")}
    env |= {k: os.environ[k] for k in PASSED if k in os.environ}
    env |= QUIET | {
        "ND_MUSICFOLDER": str(scratch / MUSIC),
        "ND_DATAFOLDER": str(scratch / DATA),
        "ND_CACHEFOLDER": str(scratch / "cache"),
        "ND_CONFIGFILE": str(scratch / "none.toml"),
    }
    if sockets is not None:
        env |= {"ND_ADDRESS": f"unix:{sockets / SOCKET}", "ND_EXTAUTH_TRUSTEDSOURCES": "@"}
        transport = httpx.HTTPTransport(uds=str(sockets / SOCKET))
        base = "http://navidrome.invalid"
    else:
        env |= {
            "ND_ADDRESS": "127.0.0.1",
            "ND_PORT": str(port),
            "ND_EXTAUTH_TRUSTEDSOURCES": "127.0.0.1/32",
        }
        transport = httpx.HTTPTransport()
        base = f"http://127.0.0.1:{port}"
    log = (scratch / "navidrome.log").open("wb")
    process = subprocess.Popen(
        [sys.executable, "-m", "shijhon.backups.tether", str(binary)],
        cwd=scratch, env=env, stdout=log, stderr=log, stdin=subprocess.PIPE,
        start_new_session=True,
    )  # fmt: skip
    log.close()
    try:
        with httpx.Client(transport=transport, base_url=base, timeout=30) as client:
            _wait(client, process, scratch)
            yield client
    finally:
        process.terminate()
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)
        if process.stdin is not None:
            process.stdin.close()
        if sockets is not None:
            shutil.rmtree(sockets, ignore_errors=True)


def _wait(client: httpx.Client, process: subprocess.Popen[bytes], scratch: Path) -> None:
    deadline = time.monotonic() + START_SECONDS
    while time.monotonic() < deadline:
        if process.poll() is not None:
            said = (scratch / "navidrome.log").read_text(errors="replace")[-600:]
            raise PracticeError(f"Navidrome exited with status {process.returncode}: {said}")
        with contextlib.suppress(httpx.HTTPError):
            if client.get("/ping").status_code == 200:
                return
        time.sleep(0.2)
    raise PracticeError(f"Navidrome did not answer within {START_SECONDS:g} s")


class _As:
    """Navidrome's Subsonic API as one account, by the trusted user header."""

    def __init__(self, client: httpx.Client) -> None:
        self.client = client

    def call(self, user: str, method: str, **params: str) -> dict[str, Any]:
        answer = self.client.get(
            f"/rest/{method}",
            params={"u": user, "v": "1.16.1", "c": "shijhon-practice", "f": "json", **params},
            headers={"Remote-User": user},
        )
        answer.raise_for_status()
        body: dict[str, Any] = answer.json()["subsonic-response"]
        if body.get("status") != "ok":
            raise PracticeError(f"{method}: {body.get('error', {}).get('message', 'refused')}")
        return body

    def audio(self, user: str, song_id: str) -> tuple[int, str]:
        sha, size = hashlib.sha256(), 0
        params = {"u": user, "v": "1.16.1", "c": "shijhon-practice", "id": song_id}
        with self.client.stream(
            "GET", "/rest/download", params=params, headers={"Remote-User": user}
        ) as answer:
            answer.raise_for_status()
            for chunk in answer.iter_bytes():
                sha.update(chunk)
                size += len(chunk)
        return size, sha.hexdigest()


def ask(client: httpx.Client, scratch: Path, result: Practice) -> None:
    """Step 5: the throwaway Navidrome asked as each account."""
    samples = json.loads((scratch / PRACTICE).read_text())
    nd = _As(client)
    version = str(nd.call(samples["reader"] or "admin", "ping").get("serverVersion", ""))
    result.checked.append(f"a throwaway Navidrome {version.split(' ')[0]} started on the copy")
    favorite = samples["favorite"]
    if favorite:
        starred = nd.call(favorite["owner"], "getStarred2")["starred2"].get("song", [])
        if favorite["song_id"] in {s["id"] for s in starred}:
            result.checked.append(f"a favorite song is {favorite['owner']}'s favorite")
        else:
            result.problems.append(
                f"{favorite['owner']}'s favorite song {favorite['song_id']} is not among"
                " that account's favorites in the restored Navidrome"
            )
    else:
        result.notes.append("nobody has a favorite song: none was checked")
    playlist = samples["playlist"]
    if playlist:
        entries = nd.call(playlist["owner"], "getPlaylist", id=playlist["playlist_id"])
        ids = [e["id"] for e in entries["playlist"].get("entry", [])]
        if ids == list(playlist["songs"]):
            result.checked.append(
                f"a playlist of {playlist['owner']} has its {len(ids)} songs, in order"
            )
        else:
            result.problems.append(
                f"{playlist['owner']}'s playlist {playlist['playlist_id']}: its songs differ"
                " from the set's, or their order does"
            )
    elif samples.get("long_playlists"):
        result.notes.append(
            "no playlist was checked: every playlist with songs has more than 200 (the"
            " sample's limit)"
        )
    else:
        result.notes.append("no playlist with songs: none was checked")
    placeholder = samples["placeholder"]
    if placeholder and samples["audio"]:
        reader = samples["reader"] or (favorite or {}).get("owner", "")
        got = nd.audio(reader, placeholder[0])
        if list(got) == samples["audio"]:
            result.checked.append("a catalog placeholder's audio is the set's file, byte for byte")
        else:
            result.problems.append(
                f"placeholder {placeholder[0]}: the restored Navidrome serves other audio"
            )
    elif samples.get("placeholders"):
        result.problems.append(
            "Shijhon records placeholders, but none of them could be checked in the copy"
        )
    else:
        result.notes.append("no catalog placeholder: none was checked")
    owned = samples["owned"]
    if owned:
        reader = samples["reader"]
        song = nd.call(reader, "getSong", id=owned[0])["song"]
        result.checked.append(
            f"one of your own songs ({song.get('title', owned[0])}) is listed (by its"
            " metadata: your music is not in a set)"
        )


@contextlib.contextmanager
def client_at(path: Path) -> Any:
    """A client of the throwaway Navidrome at its socket (started by the script)."""
    with httpx.Client(
        transport=httpx.HTTPTransport(uds=str(path)), base_url="http://navidrome.invalid",
        timeout=30,
    ) as client:  # fmt: skip
        deadline = time.monotonic() + START_SECONDS
        while True:
            with contextlib.suppress(httpx.HTTPError):
                if client.get("/ping").status_code == 200:
                    break
            if time.monotonic() > deadline:
                raise PracticeError(f"Navidrome did not answer at {path}")
            time.sleep(0.2)
        yield client


def finish(result: Practice) -> None:
    result.outcome = COMPLETED if not result.problems else FAILED


def practice(folder: Path, *, navidrome: Path | None, work: Path | None) -> Practice:
    """The whole practice restore in a scratch folder of its own, removed at the end."""
    scratch = Path(tempfile.mkdtemp(prefix="shijhon-practice-", dir=work))
    try:
        result = prepare(folder, scratch / "copy")
        if result.problems:
            return result
        if navidrome is None:
            result.notes.append(
                "no Navidrome was started (no navidrome program here: give --navidrome, or"
                " in Docker use packaging/practice-restore.sh)"
            )
            return result
        if why := can_start():
            result.notes.append(f"no Navidrome was started: {why}")
            return result
        try:
            with navidrome_on(navidrome, scratch / "copy") as client:
                ask(client, scratch / "copy", result)
        except (OSError, subprocess.SubprocessError, httpx.HTTPError, PracticeError,
                KeyError, ValueError, sqlite3.Error) as exc:  # fmt: skip
            result.problems.append(f"the throwaway Navidrome: {exc}")
        finish(result)
        return result
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def lines(result: Practice) -> list[str]:
    out = [f"ok: {line}" for line in result.checked]
    out += [f"recorded (a start of Shijhon puts it right): {line}" for line in result.differences]
    out += [f"note: {line}" for line in result.notes]
    out += [f"PROBLEM: {line}" for line in result.problems]
    out.append(
        {
            COMPLETED: "practice restore completed: the set restores and lines up",
            FILES_ONLY: "checked the files only: the set is whole and its pieces agree, but no"
            " Navidrome was started on it",
            FAILED: "the practice restore failed: do not rely on this set",
        }[result.outcome]
    )
    return out

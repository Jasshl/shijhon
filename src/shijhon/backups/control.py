"""The backup job's channel to the running Shijhon: a pause of library writes, and the
backup's outcome for the Diagnostics page.

Shijhon listens on a Unix socket in its state folder (``backup.sock``, readable and
writable by its user and group). Nothing else is offered there: Shijhon never reads a
backup set or Navidrome's database, and the job never gets more than a pause.

One line of JSON each way at a time:

- ``{"op": "pause"}``: Shijhon waits until no library write is under way (at most
  ``WAIT_SECONDS``) and holds new ones back (``locks.Pause``), then answers
  ``{"ok": true, "pause": <its identity>}`` - this Shijhon's own (a new one at each start)
  and the pause's number. Writes then wait until the job sends ``{"op": "resume"}`` - answered
  ``{"ok": true, "held": <seconds>}`` - or until ``MAX_SECONDS`` passed, or the connection
  ends: then the writes go on at once. A pause that ran out is answered ``{"ok": false,
  "why": "expired"}`` to the late resume, so the job knows its moment was not held to the
  end and does not count it. A second pause while one is held is answered ``busy``.
- ``{"op": "result", ...}``: the job's outcome (whether it worked, when, the set's name,
  size and manifest digest, how long writes were paused, a message without secrets);
  Shijhon keeps it in ``last-backup.json`` for Diagnostics - unless it keeps a later one.

So a job that dies mid-pause holds Shijhon's writes back no longer than until its
connection ends - its process ending ends it - and never longer than ``MAX_SECONDS``. And
the job counts its set only when the same pause answered its resume: a pause that ran
out, a connection that dropped, a Shijhon or a listener that started again meanwhile all
make the set not count.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import socket
import stat
import time
import uuid
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import anyio
import anyio.abc

from shijhon.locks import Pause

log = logging.getLogger(__name__)

SOCKET = "backup.sock"
LAST = "last-backup.json"
WAIT_SECONDS = 60.0  # how long a pause waits for the writes under way to end
MAX_SECONDS = 30.0  # the longest a pause holds writes back
LINE = 4096  # the longest message
FIRST_SECONDS = 10.0  # how long a connection has to say what it wants


@dataclass(frozen=True)
class Outcome:
    """A backup's outcome, as the job reports it (no secret in it)."""

    ok: bool
    at: float
    trigger: str = ""
    message: str = ""  # why it failed, or ""
    name: str = ""  # the set's folder name
    size: int = 0
    written: int = 0
    digest: str = ""  # the manifest's SHA-256
    seconds: float = 0.0
    paused_seconds: float = 0.0
    differences: int = 0
    last_ok_at: float = 0.0  # the last one that worked (this one, or an earlier one)

    @classmethod
    def of(cls, data: dict[str, Any]) -> Outcome:
        """From what a job sent: only these fields, in their types, text bounded."""
        fields: dict[str, Any] = {}
        for name, kind in (
            ("ok", bool), ("at", float), ("trigger", str), ("message", str), ("name", str),
            ("size", int), ("written", int), ("digest", str), ("seconds", float),
            ("paused_seconds", float), ("differences", int), ("last_ok_at", float),
        ):  # fmt: skip
            if name not in data:
                continue
            value = data[name]
            if kind is str:
                value = "".join(ch if ch.isprintable() else "?" for ch in str(value))[:500]
            elif kind is bool:
                value = value is True
            else:
                value = kind(value)
            fields[name] = value
        return cls(**{"ok": False, "at": 0.0, **fields})


def read_last(state_dir: Path) -> Outcome | None:
    try:
        return Outcome.of(json.loads((state_dir / LAST).read_text()))
    except (OSError, ValueError, TypeError):
        return None


def _write_last(state_dir: Path, outcome: Outcome) -> None:
    temporary = state_dir / f".{LAST}.tmp"
    fd = os.open(temporary, os.O_CREAT | os.O_TRUNC | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(json.dumps(asdict(outcome)))
    os.replace(temporary, state_dir / LAST)


class Control:
    """Shijhon's side: the socket, served for as long as Shijhon runs."""

    def __init__(self, state_dir: Path, pause: Pause) -> None:
        self.state_dir = state_dir
        self.path = state_dir / SOCKET
        self.pause = pause
        self.held = False
        self.instance = uuid.uuid4().hex  # (each start of Shijhon, each listener: its own)
        self.pauses = 0

    async def run(self) -> None:
        if len(os.fsencode(self.path)) > 100:
            log.warning(
                "backup: the backup channel's path (%s) is too long for a socket: the backup"
                " job cannot pause library writes, and makes no set; give state_dir a"
                " shorter path",
                self.path,
            )
            return
        with contextlib.suppress(FileNotFoundError):
            if stat.S_ISSOCK(os.lstat(self.path).st_mode):  # (a stopped Shijhon's)
                self.path.unlink()
        listener = await anyio.create_unix_listener(self.path, mode=0o660)
        async with listener:
            await listener.serve(self._serve)

    async def _serve(self, stream: anyio.abc.SocketStream) -> None:
        """One connection. Whatever goes wrong with it - a client that says nothing, a
        message that is not one, a result that cannot be kept - ends that connection
        alone: the listener and the next backup are not affected, and a pause it held
        is released."""
        try:
            async with stream:
                with anyio.fail_after(FIRST_SECONDS):
                    message = await _receive(stream)
                op = message.get("op")
                if op == "pause":
                    await self._pause(stream)
                elif op == "result":
                    kept = await anyio.to_thread.run_sync(self._keep, Outcome.of(message))
                    await _send(stream, {"ok": True, "kept": kept})
                else:
                    await _send(stream, {"ok": False, "why": "unknown"})
        except (TimeoutError, anyio.EndOfStream, anyio.BrokenResourceError, ValueError):
            return
        except Exception as exc:  # (never the listener's end)
            log.warning("backup: a backup channel connection failed (%s)", type(exc).__name__)

    def _keep(self, outcome: Outcome) -> bool:
        """The outcome kept for Diagnostics, unless a later one is kept already."""
        last = read_last(self.state_dir)
        if last is not None and last.at > outcome.at:
            return False
        try:
            _write_last(self.state_dir, outcome)
        except OSError as exc:
            log.warning("backup: the backup's outcome could not be kept (%s)", exc.strerror)
            return False
        return True

    async def _pause(self, stream: anyio.abc.SocketStream) -> None:
        if self.held:
            await _send(stream, {"ok": False, "why": "busy"})
            return
        self.held = True
        try:
            async with self.pause.paused(wait=WAIT_SECONDS) as held:
                if not held:
                    await _send(stream, {"ok": False, "why": "writes did not pause in time"})
                    return
                started = time.monotonic()
                self.pauses += 1
                identity = f"{self.instance}:{self.pauses}"
                log.info("backup: library writes paused for a backup")
                resumed = ended = False
                # One deadline from the moment writes are held: the grant's sending and the
                # resume's arrival both count against it.
                with anyio.move_on_after(MAX_SECONDS):
                    await _send(stream, {"ok": True, "pause": identity})
                    try:
                        resumed = (await _receive(stream)).get("op") == "resume"
                    except (anyio.EndOfStream, anyio.BrokenResourceError, ValueError):
                        ended = True
                held_for = time.monotonic() - started
            log.info("backup: library writes go on (paused %.2f s)", held_for)
            if resumed:
                await _send(stream, {"ok": True, "held": round(held_for, 3), "pause": identity})
            elif not ended:
                # Ran out: the writes went on at once; the job's late resume gets the news.
                with (
                    anyio.move_on_after(10),
                    contextlib.suppress(anyio.EndOfStream, anyio.BrokenResourceError, ValueError),
                ):
                    await _receive(stream)
                await _send(stream, {"ok": False, "why": "expired"})
        finally:
            self.held = False


async def _receive(stream: anyio.abc.SocketStream) -> dict[str, Any]:
    buffer = b""
    while b"\n" not in buffer:
        buffer += await stream.receive(LINE)
        if len(buffer) > LINE:
            raise ValueError("too long")
    data = json.loads(buffer.split(b"\n", 1)[0])
    if not isinstance(data, dict):
        raise ValueError("not an object")
    return data


async def _send(stream: anyio.abc.SocketStream, data: dict[str, Any]) -> None:
    with contextlib.suppress(anyio.BrokenResourceError, anyio.ClosedResourceError):
        await stream.send(json.dumps(data).encode() + b"\n")


# --- the job's side ------------------------------------------------------------------


class Unreachable(RuntimeError):
    """No Shijhon answers on the socket (none runs, or another version)."""


class PauseFailed(RuntimeError):
    """The pause was not given, or not held to the end; the message says why."""


def _ask(sock: socket.socket, data: dict[str, Any], timeout: float) -> dict[str, Any]:
    sock.settimeout(timeout)
    sock.sendall(json.dumps(data).encode() + b"\n")
    buffer = b""
    while b"\n" not in buffer:
        chunk = sock.recv(LINE)
        if not chunk:
            raise PauseFailed("Shijhon closed the backup channel")
        buffer += chunk
    answer = json.loads(buffer.split(b"\n", 1)[0])
    return answer if isinstance(answer, dict) else {}


def connect(state_dir: Path) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(str(state_dir / SOCKET))
    except OSError as exc:  # (none there, none listening, a path too long for a socket)
        sock.close()
        raise Unreachable(str(exc)) from None
    return sock


@dataclass
class Held:
    """A granted pause: its identity, and afterwards how long the writes were held."""

    pause: str
    seconds: float = 0.0


@contextlib.contextmanager
def paused(sock: socket.socket) -> Iterator[Held]:
    """Shijhon's library writes held back for the ``with`` block. :class:`PauseFailed`
    when the pause is not given, and at the end when it was not held to the end - it ran
    out, the channel broke, or another pause (a Shijhon or listener started again)
    answered: the block's moment then does not count."""
    try:
        answer = _ask(sock, {"op": "pause"}, WAIT_SECONDS + 10)
    except (OSError, ValueError) as exc:
        raise PauseFailed(f"the pause was not given ({exc})") from None
    if not answer.get("ok") or not isinstance(answer.get("pause"), str):
        raise PauseFailed(f"the pause was not given: {answer.get('why', 'refused')}")
    held = Held(str(answer["pause"]))
    yield held
    try:
        answer = _ask(sock, {"op": "resume"}, 10)
    except (OSError, ValueError) as exc:
        raise PauseFailed(f"the pause was not held to the end ({exc})") from None
    if not answer.get("ok"):
        raise PauseFailed(f"the pause was not held to the end: {answer.get('why')}")
    if answer.get("pause") != held.pause:
        raise PauseFailed("the pause was not held to the end: another pause answered")
    held.seconds = float(answer.get("held", 0.0))


def report(state_dir: Path, outcome: Outcome) -> bool:
    """Tell a running Shijhon the outcome; whether it kept it (False: none answers, or it
    keeps a later one, or could not keep it)."""
    try:
        sock = connect(state_dir)
    except (Unreachable, OSError):
        return False
    with sock:
        try:
            return bool(_ask(sock, {"op": "result", **asdict(outcome)}, 10).get("kept"))
        except (OSError, ValueError, PauseFailed):
            return False

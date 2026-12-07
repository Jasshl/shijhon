"""Shijhon's health answer and how it is asked for, without the service: ``/health``'s
states and their words (``STATES``), the report made of them, where Shijhon is asked on its
own machine (``probe_url``), and how an answer is told from another service's.

The service's ``readiness.py`` makes the report; ``shijhon check``, the Compose health check
(``python -m shijhon.health``) and setup.sh (through ``shijhon check``) read it. Each result
is a key and a state from ``STATES``, which gives its words, its plain reason and the next
step, so that whoever has only the states says the same as the server. Only the server adds
a detail (Diagnostics): ``/health`` carries the states alone, no addresses, names or
secrets.

This module imports little (the configuration's model alone): a health probe runs it every
half minute.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import textwrap
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

HEALTH_PATH = "/health"
PROBE_TIMEOUT = 8.0  # seconds the Compose health check waits for an answer
BODY_LIMIT = 64 * 1024  # a health answer is far smaller: a longer body is someone else's

LINE_WIDTH = 88  # the report's lines are wrapped at this width
REQUIRED = ("navidrome", "library")  # apps can use the library when these are ok
# ... and states that make the answer "not ready" although apps still reach the library,
# so that deploy gates and monitors catch them: a Navidrome older than Shijhon needs.
BLOCKING = {"version": frozenset({"older"})}


@dataclass(frozen=True)
class State:
    words: str  # a few words: "Answering", "Paused"
    level: str  # "ok", "off" (not set up: nothing wrong), "wait" or "problem"
    reason: str  # a plain sentence
    step: str = ""  # what to do, when something can be done


NAMES = {
    "navidrome": "Navidrome",
    "library": "Library",
    "version": "Navidrome version",
    "writes": "Catalog additions",
    "grouping": "Album grouping",
    "catalog": "Catalog",
    "audio": "Add-on audio",
}

STATES: dict[str, dict[str, State]] = {
    "navidrome": {
        "unchecked": State(
            "Not known yet",
            "wait",
            "The check did not finish in time; it is asked again.",
        ),
        "answering": State("Answering", "ok", "Shijhon's service account signs in to Navidrome."),
        "not answering": State(
            "Not answering",
            "problem",
            "Navidrome does not answer Shijhon.",
            "Check that Navidrome is running and that [navidrome] url (or socket) in"
            " Shijhon's configuration points at it.",
        ),
        "starting": State(
            "Starting",
            "wait",
            "Navidrome answers, and Shijhon is still reading its configuration: requests"
            " are not passed on until then.",
            "Wait a moment.",
        ),
        "refused": State(
            "Sign-in refused",
            "problem",
            "Navidrome refuses Shijhon's service account: its name or password is wrong.",
            "Check [navidrome] user and password_file in Shijhon's configuration against"
            " the account in Navidrome.",
        ),
        "not admin": State(
            "Not an admin",
            "problem",
            "Shijhon's service account is not a Navidrome admin.",
            "Make it an admin under Users in Navidrome.",
        ),
    },
    "library": {
        "unchecked": State(
            "Not known yet",
            "wait",
            "The check did not finish in time; it is asked again.",
        ),
        "ready": State("Ready", "ok", "The configured library is there and its index is ready."),
        "preparing": State(
            "Preparing",
            "wait",
            "Shijhon is reading the library for the first time, or preparing its index"
            " again. Apps get their lists once it is done.",
            "Wait a few minutes. A large library takes longer.",
        ),
        "not visible": State(
            "Not visible",
            "problem",
            "Navidrome shows Shijhon's service account no library with the configured"
            " number: it has none, or the account cannot see it.",
            "Set [navidrome] library_id in Shijhon's configuration to the library's number"
            " (Libraries in Navidrome), or give the service account access to that library"
            " under Users in Navidrome.",
        ),
        "no access": State(
            "No access",
            "problem",
            "Shijhon's service account cannot read the configured library.",
            "Give the account access to that library under Users in Navidrome.",
        ),
        "unknown": State(
            "Unknown",
            "wait",
            "Not known until Navidrome takes Shijhon's service account.",
        ),
        "not readable": State(
            "Not readable",
            "problem",
            "Shijhon could not read its own library index just now.",
            "Look at Shijhon's log; it is asked again in a moment.",
        ),
    },
    "writes": {
        "allowed": State(
            "Allowed",
            "ok",
            "Navidrome's configuration says it keeps missing files (Scanner.PurgeMissing is"
            " never), so catalog albums can be added to the library.",
        ),
        "allowed as declared": State(
            "Allowed",
            "ok",
            "Navidrome does not show its configuration; [navidrome] purge_missing in"
            " Shijhon's configuration declares that it keeps missing files, so catalog"
            " albums can be added to the library.",
        ),
        "purges": State(
            "Paused",
            "problem",
            "Navidrome's configuration says it removes missing files (Scanner.PurgeMissing"
            " is not never), so nothing is added to the library: it would remove the"
            " favorites, ratings and playlist entries of catalog songs.",
            "Set Navidrome's Scanner.PurgeMissing to never (ND_SCANNER_PURGEMISSING=never)"
            " and restart Navidrome.",
        ),
        "purges as declared": State(
            "Paused",
            "problem",
            "[navidrome] purge_missing in Shijhon's configuration declares that Navidrome"
            " removes missing files, so nothing is added to the library.",
            "Set Navidrome's Scanner.PurgeMissing to never, then [navidrome] purge_missing"
            ' = "never" in Shijhon\'s configuration.',
        ),
        "unknown": State(
            "Paused",
            "problem",
            "Navidrome does not show its configuration (its DevUIShowConfig is off), so"
            " Shijhon cannot tell whether it keeps missing files, and adds nothing to the"
            " library.",
            "Turn Navidrome's DevUIShowConfig on, or set [navidrome] purge_missing ="
            ' "never" in Shijhon\'s configuration if Navidrome runs with that.',
        ),
        "unreachable": State(
            "Paused",
            "wait",
            "Nothing is added to the library while Navidrome does not answer Shijhon's"
            " service account.",
        ),
        "unchecked": State(
            "Not known yet",
            "wait",
            "Not known yet: Navidrome's configuration did not come within the check's time."
            " It is asked again.",
        ),
    },
    "version": {
        "tested": State("Tested", "ok", "Navidrome runs the version Shijhon is tested with."),
        "newer": State(
            "Newer",
            "ok",
            "Navidrome is newer than the version Shijhon is tested with.",
        ),
        "older": State(
            "Too old",
            "problem",
            "Navidrome is older than the version Shijhon needs, so Shijhon cannot check"
            " apps' sign-ins: what it adds for apps, such as catalog results and songs,"
            " fails.",
            "Update Navidrome to the version Shijhon is tested with (Upgrades in the"
            " deployment guide).",
        ),
        "not told": State("Not told", "ok", "Navidrome did not say its version."),
        "unreachable": State(
            "Not known",
            "wait",
            "Not known while Navidrome does not answer Shijhon's service account.",
        ),
        "unchecked": State(
            "Not known yet",
            "wait",
            "The check did not finish in time; it is asked again.",
        ),
    },
    "grouping": {
        "following": State(
            "Followed",
            "ok",
            "Shijhon follows the album grouping Navidrome uses for the library.",
        ),
        "by folder": State(
            "By folder",
            "ok",
            "The library groups albums by folder. Catalog songs are kept in a folder of"
            " their own, so Shijhon adds catalog albums but does not complete albums you"
            " own part of.",
        ),
        "not followable": State(
            "Not followed",
            "ok",
            "The library's album grouping in Navidrome uses details catalog songs do not"
            " carry, so Shijhon adds catalog albums but does not complete albums you own"
            " part of.",
        ),
        "changed": State(
            "Changed",
            "problem",
            "The library's album grouping in Navidrome changed after Shijhon noted it."
            " Navidrome gives regrouped albums new IDs, which no longer match Shijhon's"
            " records, so nothing is added to the library.",
            "Set the library's Album grouping in Navidrome back, or keep the new grouping"
            " here on Diagnostics once Navidrome has scanned the library again.",
        ),
        "not shown": State(
            "Not known",
            "problem",
            "The library has no album grouping of its own in Navidrome, and Navidrome does"
            " not show its configuration (its DevUIShowConfig is off), so Shijhon cannot tell"
            " how albums are grouped and adds nothing to the library.",
            "Turn Navidrome's DevUIShowConfig on, or give the library in Navidrome's library"
            " settings the Album grouping it uses now (PID.Album in Navidrome's"
            " configuration).",
        ),
        "unreachable": State(
            "Not known",
            "wait",
            "Not known while Navidrome does not answer Shijhon's service account.",
        ),
        "unchecked": State(
            "Not known yet",
            "wait",
            "The library's album grouping was not read within the check's time. It is asked again.",
        ),
    },
    "catalog": {
        "on": State("On", "ok", "The catalog answers."),
        "unchecked": State(
            "Not known yet",
            "wait",
            "A catalog is connected; whether it answers is not known yet. Diagnostics checks it.",
        ),
        "off": State(
            "Off",
            "off",
            "No catalog is chosen, so apps show your library alone. Choose one on the"
            " dashboard's Add-ons page (Use its catalog).",
        ),
        "awaiting restart": State(
            "Waiting for a restart",
            "wait",
            "Another catalog is saved: it is used once Shijhon restarts.",
            "Restart Shijhon (Diagnostics' Restart).",
        ),
        "not connected": State(
            "Not connected",
            "problem",
            "A catalog is chosen but not connected: it starts with the next restart, or its"
            " settings need a look.",
            "See the dashboard's Catalog page.",
        ),
        "failing": State(
            "Not answering",
            "problem",
            "The catalog did not answer its last check, or rests after errors.",
            "See the dashboard's Catalog page.",
        ),
    },
    "audio": {
        "ok": State("Working", "ok", "The add-ons that deliver audio are working."),
        "unchecked": State(
            "Not known yet",
            "wait",
            "The add-ons' state was not known within the check's time.",
        ),
        "none": State(
            "None",
            "off",
            "No add-on delivers audio, so catalog songs you don't own cannot play. Add one"
            " on the dashboard's Add-ons page.",
        ),
        "cooling down": State(
            "Cooling down",
            "wait",
            "No add-on that delivers audio is working now: they rest after errors or"
            " their limits, and are asked again afterwards.",
            "See the dashboard's Add-ons page.",
        ),
        "attention": State(
            "Needs attention",
            "problem",
            "An add-on needs attention: it asks for a sign-in, cannot be reached, or fails.",
            "See the dashboard's Add-ons page.",
        ),
        "not checked": State(
            "Not checked yet",
            "wait",
            "The add-ons are checked when they are first asked for audio, or when the"
            " dashboard's Add-ons or Diagnostics page opens.",
        ),
    },
}


@dataclass(frozen=True)
class Result:
    key: str
    state: str
    detail: str = ""  # the server's own words beside the reason (Diagnostics only)
    value: str = ""  # what the state is about, as found with it (Diagnostics' forms only)

    @property
    def name(self) -> str:
        return NAMES.get(self.key, self.key)

    @property
    def known(self) -> State:
        """The state's words; a state this version does not know (from another version's
        ``/health``) is a problem, said as it came."""
        found = STATES.get(self.key, {}).get(self.state)
        return found or State(self.state.capitalize() or "Unknown", "problem", self.state)

    @property
    def ok(self) -> bool:
        return self.known.level == "ok"

    @property
    def required(self) -> bool:
        return self.key in REQUIRED


@dataclass(frozen=True)
class Report:
    results: tuple[Result, ...]

    @property
    def usable(self) -> bool:
        """Whether apps can use the library."""
        found = {result.key: result for result in self.results}
        return all(key in found and found[key].ok for key in REQUIRED)

    @property
    def ready(self) -> bool:
        """Whether apps can use the library and nothing ``BLOCKING`` stands in the way."""
        blocked = any(r.state in BLOCKING.get(r.key, ()) for r in self.results)
        return self.usable and not blocked

    def get(self, key: str) -> Result | None:
        return next((result for result in self.results if result.key == key), None)

    def health(self) -> dict[str, Any]:
        """``/health``'s answer: coarse states only."""
        return {
            "status": "ready" if self.ready else "not ready",
            "serving": True,
            **{result.key: result.state for result in self.results},
        }

    @classmethod
    def unknown(cls, *, optional: bool = True) -> Report:
        """The report when the check could not finish (it failed, or ran out of time):
        every result not known yet - a recognized "not ready" answer."""
        keys: tuple[str, ...] = ("navidrome", "library", "version", "writes", "grouping")
        keys += ("catalog", "audio") if optional else ()
        return cls(tuple(Result(key, "unchecked") for key in keys))

    @classmethod
    def from_health(cls, answer: Mapping[str, Any]) -> Report:
        """The report ``/health`` describes (``shijhon check``)."""
        return cls(
            tuple(
                Result(key, str(answer[key])) for key in NAMES if isinstance(answer.get(key), str)
            )
        )

    def lines(self) -> list[str]:
        """The report in words, for a terminal or a bug report: the verdict, then each
        result with its reason and the next step, wrapped at ``LINE_WIDTH``."""
        if self.ready:
            verdict = "Ready: apps can use the library."
        elif self.usable:
            verdict = "Not ready: apps can use the library, but a problem below needs fixing."
        else:
            verdict = "Not ready: apps cannot use the library yet."
        width = max((len(result.name) for result in self.results), default=0) + 2
        lines = [verdict, ""]
        for result in self.results:
            state = result.known
            texts = [f"{state.words}. {state.reason}", result.detail]
            texts.append(f"Next: {state.step}" if state.step and not result.ok else "")
            first = f"  {result.name:<{width}}"
            for text in filter(None, texts):
                lines += textwrap.wrap(
                    text,
                    LINE_WIDTH,
                    initial_indent=first,
                    subsequent_indent=" " * len(first),
                    break_on_hyphens=False,
                    break_long_words=False,
                )
                first = " " * len(first)
        return lines


def health_path(server: Any = None) -> str:
    """The path the service answers its health at, as it sees requests: under a URL path
    prefix, Shijhon strips the prefix before it routes (part C), so this stays bare.
    ``server``: the ``[server]`` settings."""
    return HEALTH_PATH


def probe_url(server: Any) -> str:
    """Where Shijhon's health answer is asked on its own machine: ``[server]`` host and port
    (an address on every interface is asked at the loopback one), and its URL path prefix
    once, where the settings have one (``path_prefix``)."""
    host = str(server.host)
    if host in ("", "0.0.0.0"):  # noqa: S104 (where it listens: asked on this machine)
        host = "127.0.0.1"
    elif host == "::":
        host = "::1"
    if ":" in host:
        host = f"[{host}]"
    prefix = str(getattr(server, "path_prefix", "") or "").strip("/")
    return f"http://{host}:{server.port}{'/' + prefix if prefix else ''}{health_path(server)}"


@dataclass(frozen=True)
class Answer:
    """What came back: "ready", "not ready" (``report`` says why), "starting" (Shijhon
    answers, its startup is not done), or "foreign" (not Shijhon's health answer: a reverse
    proxy's error page, another service)."""

    kind: str
    report: Report | None = None


def read_answer(status: int, body: Any) -> Answer:
    """An HTTP status and JSON body, checked: Shijhon's envelope, its required results, and
    the HTTP status agreeing with them."""
    if not isinstance(body, dict) or body.get("serving") is not True:
        return Answer("foreign")
    said = body.get("status")
    if said == "starting":
        return Answer("starting") if status == 503 else Answer("foreign")
    if said not in ("ready", "not ready") or not all(
        isinstance(body.get(key), str) for key in (*REQUIRED, "writes")
    ):
        return Answer("foreign")
    report = Report.from_health(body)
    if report.ready != (said == "ready") or status != (200 if report.ready else 503):
        return Answer("foreign")
    return Answer(said, report)


def finite(text: str) -> float:
    """A number of seconds, finite and 0 or more (``--wait``)."""
    value = float(text)
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError("a finite number of seconds, 0 or more")
    return value


def main(argv: list[str] | None = None) -> int:
    """``python -m shijhon.health``: the Compose health check. Exit status 0 when apps can
    use the library through the Shijhon at the configuration's address, else 1."""
    parser = argparse.ArgumentParser(prog="python -m shijhon.health")
    parser.add_argument("--config", type=Path, help="TOML configuration file")
    parser.add_argument("--url", help="the health answer's address (default: probe_url)")
    args = parser.parse_args(argv)
    url = args.url
    if not url:
        from shijhon.config import load_settings

        try:
            url = probe_url(load_settings(args.config).server)
        except Exception as exc:
            print(f"shijhon health: the configuration cannot be read ({type(exc).__name__})",
                  file=sys.stderr)  # fmt: skip
            return 1
    try:
        with urllib.request.urlopen(url, timeout=PROBE_TIMEOUT) as response:  # noqa: S310
            status, raw = response.status, response.read(BODY_LIMIT + 1)
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read(BODY_LIMIT + 1)
    except (OSError, ValueError) as exc:
        print(f"shijhon health: no answer ({type(exc).__name__})", file=sys.stderr)
        return 1
    try:
        body = json.loads(raw) if len(raw) <= BODY_LIMIT else None
    except ValueError:
        body = None
    answer = read_answer(status, body)
    print(f"shijhon health: {answer.kind}")
    return 0 if answer.kind == "ready" else 1


if __name__ == "__main__":
    raise SystemExit(main())

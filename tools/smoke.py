"""A smoke check of a running installation, through Shijhon's address: Shijhon answers
``ping``, Navidrome's library is scanned, ``search3`` finds a song of the library, and that
song streams. The continuous integration runs it after ``setup.sh`` (``.github/workflows/
ci.yml``); it works against any installation with an admin account:

    python3 tools/smoke.py --url http://127.0.0.1:4533 --user NAME \\
        --password-file FILE --query "a song's title"

Only the Python standard library is used, so the system's ``python3`` runs it. Credentials
are sent as a salted token and are never printed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

API_VERSION = "1.16.1"
CLIENT = "smoke"


class Smoke:
    def __init__(self, url: str, user: str, password: str, timeout: float) -> None:
        self.url = url.rstrip("/")
        self.user = user
        self.password = password
        self.timeout = timeout

    def address(self, endpoint: str, **params: str) -> str:
        salt = secrets.token_hex(8)
        token = hashlib.md5((self.password + salt).encode(), usedforsecurity=False).hexdigest()
        query = {"u": self.user, "t": token, "s": salt, "v": API_VERSION, "c": CLIENT}
        query.update(params)
        return f"{self.url}/rest/{endpoint}?{urllib.parse.urlencode(query)}"

    def call(self, endpoint: str, **params: str) -> dict[str, Any]:
        with urllib.request.urlopen(  # noqa: S310 - an http(s) address given by the caller
            self.address(endpoint, f="json", **params), timeout=self.timeout
        ) as answer:
            body = json.load(answer)["subsonic-response"]
        if body.get("status") != "ok":
            raise SystemExit(f"{endpoint}: {body.get('error', body)}")
        return dict(body)

    def stream(self, song_id: str) -> tuple[int, str, int]:
        """The status, content type and length of a song's stream, read in full."""
        with urllib.request.urlopen(  # noqa: S310
            self.address("stream", id=song_id), timeout=self.timeout
        ) as answer:
            size = 0
            while chunk := answer.read(65536):
                size += len(chunk)
            return answer.status, answer.headers.get("Content-Type", ""), size


def wait(what: str, deadline: float, attempt: Any) -> Any:
    """``attempt()`` until it returns something other than None, or the deadline passes."""
    last = ""
    while time.monotonic() < deadline:
        try:
            found = attempt()
        except (OSError, urllib.error.URLError, ValueError) as error:
            last = f" ({error})"
            found = None
        if found is not None:
            return found
        time.sleep(2)
    raise SystemExit(f"{what}: no answer in time{last}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--url", required=True, help="Shijhon's address, as apps use it")
    parser.add_argument("--user", required=True, help="an admin account of Navidrome")
    parser.add_argument("--password-file", required=True, type=Path)
    parser.add_argument("--query", required=True, help="a search that finds a library song")
    parser.add_argument("--wait", type=float, default=180, help="seconds to wait in all")
    args = parser.parse_args()
    password = args.password_file.read_text().splitlines()[0]
    smoke = Smoke(args.url, args.user, password, timeout=30)
    deadline = time.monotonic() + args.wait

    wait("ping", deadline, lambda: smoke.call("ping") or None)
    print("ping: ok")

    smoke.call("startScan")

    def scanned() -> int | None:
        status = smoke.call("getScanStatus")["scanStatus"]
        if status.get("scanning") or not status.get("count"):
            return None
        return int(status["count"])

    print(f"scan: {wait('the library scan', deadline, scanned)} files")

    def found() -> dict[str, Any] | None:
        songs = smoke.call("search3", query=args.query)["searchResult3"].get("song", [])
        return songs[0] if songs else None

    song = wait(f"search3 for {args.query!r}", deadline, found)
    print(f"search3: {song['title']!r} by {song.get('artist', '?')!r}")

    status, content_type, size = smoke.stream(song["id"])
    print(f"stream: {status}, {content_type}, {size} bytes")
    if status != 200 or not content_type.startswith("audio/") or size == 0:
        raise SystemExit("stream: not the song's audio")
    expected = song.get("size")
    if expected and size != int(expected):
        raise SystemExit(f"stream: {size} bytes, the song has {expected}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

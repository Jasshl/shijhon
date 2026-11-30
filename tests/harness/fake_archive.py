"""A stand-in for the Internet Archive: invented netlabel releases, answered as the
Archive's API answers (``/advancedsearch.php``, ``/metadata/{id}``, ``/services/img/{id}``,
``/download/{id}/{file}``), through ``handler`` for an ``httpx.MockTransport``, or over a
real socket as the ASGI application ``asgi``. Every request is counted, and a test can
make the Archive busy or fail."""

from __future__ import annotations

import hashlib
import json
import re
import threading
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import httpx

BY = "http://creativecommons.org/licenses/by/3.0/"
BY_SA = "https://creativecommons.org/licenses/by-sa/4.0/"
BY_ND = "http://creativecommons.org/licenses/by-nd/2.5/"
ZERO = "http://creativecommons.org/publicdomain/zero/1.0/"
NONCOMMERCIAL = "http://creativecommons.org/licenses/by-nc-sa/3.0/"


def item(
    identifier: str,
    title: str,
    creator: str | list[str],
    files: list[dict[str, Any]],
    *,
    licenseurl: str | None = BY,
    date: str | None = "2014-03-02",
    collection: list[str] | None = None,
    mediatype: str = "audio",
    **metadata: Any,
) -> dict[str, Any]:
    """An item's metadata answer."""
    described = {
        "identifier": identifier,
        "title": title,
        "creator": creator,
        "mediatype": mediatype,
        "collection": collection or ["a-made-up-netlabel", "netlabels"],
        **metadata,
    }
    if licenseurl is not None:
        described["licenseurl"] = licenseurl
    if date is not None:
        described["date"] = date
    return {"metadata": described, "files": files, "dir": f"/0/items/{identifier}"}


def mp3(name: str, title: str | None, length: str, track: str | None = None, **more: Any) -> Any:
    """A file a label uploaded, with the copies the Archive derives from it."""
    stem = name.rsplit(".", 1)[0]
    original = {"name": name, "source": "original", "format": "VBR MP3", "length": length}
    if title is not None:
        original["title"] = title
    if track is not None:
        original["track"] = track
    original.update(more)
    return [
        original,
        {"name": f"{stem}.ogg", "source": "derivative", "format": "Ogg Vorbis",
         "original": name, "length": length},
        {"name": f"{stem}_64kb.mp3", "source": "derivative", "format": "64Kbps MP3",
         "original": name, "length": length},
        {"name": f"{stem}.png", "source": "derivative", "format": "PNG", "original": name},
    ]  # fmt: skip


def invented() -> dict[str, dict[str, Any]]:
    """A small made-up collection: every name, title and identifier is invented."""
    lanterns = item(
        "mun014_paper_lanterns",
        "[MUN014] Hollow Pines - Paper Lanterns",
        "Hollow Pines",
        [
            *mp3("01_first_light.mp3", "First Light", "187.4", "1/3", artist="Hollow Pines",
                 genre="Ambient"),
            *mp3("02_paper_lanterns.mp3", "Paper Lanterns", "04:12", "2/3",
                 artist="Hollow Pines", genre="Ambient"),
            *mp3("03_low_tide.mp3", "Low Tide", "241.02", "3/3",
                 artist="Hollow Pines feat. Mira Sol", genre="Ambient"),
            {"name": "cover.jpg", "source": "original", "format": "JPEG"},
            {"name": "mun014_paper_lanterns_meta.xml", "source": "original", "format": "Metadata"},
        ],
        subject="ambient; drone; lanterns",
        publisher="Munin Tapes",
    )  # fmt: skip
    rooms = item(
        "three-rooms-live",
        "Three Rooms (Live)",
        "Hollow Pines",
        [
            # Lossless uploads without titles: the Archive's FLAC copy is the audio.
            {"name": "01_North_Room.wav", "source": "original", "format": "WAVE",
             "length": "301.5", "track": "01"},
            {"name": "01_North_Room.flac", "source": "derivative", "format": "Flac",
             "original": "01_North_Room.wav", "length": "301.5"},
            {"name": "01_North_Room.mp3", "source": "derivative", "format": "VBR MP3",
             "original": "01_North_Room.wav", "length": "301.5"},
            {"name": "02_South_Room.wav", "source": "original", "format": "WAVE",
             "length": "280.0", "track": "02"},
            {"name": "02_South_Room.flac", "source": "derivative", "format": "Flac",
             "original": "02_South_Room.wav", "length": "280.0"},
        ],
        licenseurl="https://creativecommons.org/publicdomain/zero/1.0/",
        date="2019-11-30 00:00:00",
    )  # fmt: skip
    split = item(
        "kiln-split-07",
        "Kiln Split 07",
        ["Mira Sol", "Odd Ferry"],
        [
            *mp3("a_side.mp3", "Salt Road", "200", None, artist="Mira Sol"),
            *mp3("b_side.mp3", "Ferry Lights", "195.5", None, artist="Odd Ferry"),
        ],
        licenseurl=BY_SA,
        date=None,
        year="2021",
    )
    noncommercial = item(
        "noncommercial-lanterns",
        "Lanterns For Sale",
        "Hollow Pines",
        mp3("one.mp3", "Not Offered", "100", "1"),
        licenseurl=NONCOMMERCIAL,
    )
    unlicensed = item(
        "kept-out-unlicensed",
        "Lanterns Without A License",
        "Hollow Pines",
        mp3("one.mp3", "No License", "100", "1"),
        licenseurl=None,
    )
    marked = item(
        "kept-out-mark",
        "Lanterns Of Unknown Standing",
        "Hollow Pines",
        mp3("one.mp3", "Marked Public", "100", "1"),
        licenseurl="https://creativecommons.org/publicdomain/mark/1.0/",
    )
    listed = (lanterns, rooms, split, noncommercial, unlicensed, marked)
    return {i["metadata"]["identifier"]: i for i in listed}


class FakeArchive:
    def __init__(self, items: dict[str, dict[str, Any]] | None = None) -> None:
        self.items = invented() if items is None else items
        self.audio: dict[tuple[str, str], bytes] = {}  # (identifier, file) -> its bytes
        self.log: list[str] = []  # "search <q>", "metadata <id>", "download <id>/<file>"
        self.status: int | None = None  # every API answer has this status instead
        self.retry_after: str | None = None
        self.lock = threading.Lock()

    def asked(self, kind: str | None = None) -> list[str]:
        with self.lock:
            return [line for line in self.log if kind is None or line.startswith(kind + " ")]

    def clear(self) -> None:
        with self.lock:
            self.log.clear()

    # --- answers ------------------------------------------------------------------------

    def _note(self, line: str) -> None:
        with self.lock:
            self.log.append(line)

    def _matching(self, query: str) -> list[dict[str, Any]]:
        """The items a query finds: its words (or its creator) and the collection, as the
        Archive would; the query's own license filter is applied too, so a test sees that
        the add-on asks for it - items of other licenses are found without it."""
        creator = re.search(r'creator:"([^"]*)"', query)
        filtered = "licenseurl:(" in query
        terms = re.match(r"\(([^)]*)\) AND ", query)
        wanted = [w.lower() for w in terms.group(1).split()] if terms else []
        found = []
        for answer in self.items.values():
            meta = answer["metadata"]
            if "netlabels" not in meta["collection"] and "collection:netlabels" in query:
                continue
            url = str(meta.get("licenseurl", ""))
            if filtered and not re.search(
                r"creativecommons\.org/(licenses/(by|by-sa|by-nd|by-nc|by-nc-sa|by-nc-nd)/|publicdomain/zero/)",
                url,
            ):
                continue
            creators = meta["creator"] if isinstance(meta["creator"], list) else [meta["creator"]]
            if creator is not None:
                # (Its words, as the Archive matches a creator: "Hollow" finds "Hollow Pines".)
                said = creator.group(1).lower().split()
                if not any(all(w in c.lower().split() for w in said) for c in creators):
                    continue
            text = " ".join(
                [meta["title"], *creators, str(meta.get("subject", "")),
                 *(str(f.get("title", "")) for f in answer["files"])]
            ).lower()  # fmt: skip
            if all(word in text for word in wanted):
                found.append(meta)
        return found

    def answer(self, method: str, url: str) -> tuple[int, dict[str, str], bytes]:
        parts = urlsplit(url)
        path, query = unquote(parts.path), parse_qs(parts.query)
        if path.startswith("/download/"):
            identifier, _, file = path[len("/download/") :].partition("/")
            self._note(f"download {identifier}/{file}")
            audio = self.audio.get((identifier, file))
            if audio is None:
                return 404, {}, b""
            kind = "audio/flac" if file.endswith(".flac") else "audio/mpeg"
            tag = '"' + hashlib.sha256(audio).hexdigest()[:16] + '"'  # (strong, as the Archive's)
            return 200, {"content-type": kind, "accept-ranges": "bytes", "etag": tag}, audio
        if path.startswith("/services/img/"):
            self._note(f"image {path.rsplit('/', 1)[-1]}")
            return 200, {"content-type": "image/jpeg"}, b"\xff\xd8\xff\xe0 a picture"
        if self.status is not None:
            headers = {"retry-after": self.retry_after} if self.retry_after else {}
            self._note(f"refused {path}")
            return self.status, headers, b"busy"
        if path == "/advancedsearch.php":
            asked = query.get("q", [""])[0]
            self._note(f"search {asked}")
            rows, page = int(query.get("rows", ["50"])[0]), int(query.get("page", ["1"])[0])
            fields = query.get("fl[]", [])
            docs = self._matching(asked)
            shown = [
                {k: v for k, v in meta.items() if k in fields}
                for meta in docs[(page - 1) * rows : page * rows]
            ]
            body = {"response": {"numFound": len(docs), "start": (page - 1) * rows, "docs": shown}}
            return 200, {"content-type": "application/json"}, json.dumps(body).encode()
        if path.startswith("/metadata/"):
            identifier = path[len("/metadata/") :]
            self._note(f"metadata {identifier}")
            body = self.items.get(identifier, {})
            return 200, {"content-type": "application/json"}, json.dumps(body).encode()
        return 404, {}, b""

    def handler(self, request: httpx.Request) -> httpx.Response:
        status, headers, body = self.answer(request.method, str(request.url))
        return httpx.Response(status, headers=headers, content=body)

    async def asgi(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        """The same answers over HTTP (``tests.harness.running.RunningServer``)."""
        if scope["type"] != "http":
            return
        url = "http://archive.test" + scope["raw_path"].decode()
        if scope["query_string"]:
            url += "?" + scope["query_string"].decode()
        status, headers, body = self.answer(scope["method"], url)
        listed = [(k.encode(), v.encode()) for k, v in headers.items()]
        listed.append((b"content-length", str(len(body)).encode()))
        await send({"type": "http.response.start", "status": status, "headers": listed})
        await send({"type": "http.response.body", "body": body})

"""Whether the pieces of a backup set agree, read from copies: before a set is published
(``job``), and in a practice restore (``practice``).

Every placeholder Shijhon's database records has its file in the set's placeholder folder,
with Shijhon's markers for that catalog track and of its kind (the silent placeholder, or
delivered audio); every audio file in the folder is recorded; Navidrome's database lists
each recorded placeholder with its song ID at its path, as a present file in the library
Shijhon serves, and lists no other present song in the placeholder folder there; favorites
and playlist entries name songs Navidrome's database has.

Files that a start of Shijhon takes out again - those of new placeholders being written
when a stop came (``pending_placeholders``) and of a release being added back from its
record (``restoring_at``): files without a row, which the start removes - are a
``difference``: recorded in the manifest, and the set still counts. Any other disagreement
is a ``problem`` and the set is not published - also a recorded song whose file is missing
or wrong, whatever a start might do about it: only what the set itself holds counts.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from shijhon.backups import sets
from shijhon.placeholders import tags as tagging

SHOWN = 5  # examples named per kind of problem
Note = Callable[[str, "sqlite3.Row | None", str], None]


@dataclass(frozen=True)
class Favorite:
    song_id: str
    owner: str  # the user name of the account whose favorite it is
    path: str  # the song's library path


@dataclass(frozen=True)
class Playlist:
    playlist_id: str
    name: str
    owner: str
    songs: tuple[str, ...]  # in order


@dataclass
class Lineup:
    checked: list[str] = field(default_factory=list)  # what lined up, a line each
    problems: list[str] = field(default_factory=list)
    differences: list[str] = field(default_factory=list)
    # Samples a practice restore asks the throwaway Navidrome about.
    placeholder: tuple[str, str] | None = None  # (song ID, library path)
    favorite: Favorite | None = None
    playlist: Playlist | None = None
    owned: tuple[str, str] | None = None  # (song ID, library path) of an own song
    reader: str = ""  # the user name of an account that may read the library
    placeholders: int = 0  # placeholders Shijhon records
    long_playlists: int = 0  # playlists with songs, all longer than the sample's limit


class _Named:
    """Lines of one kind: counted, a few named."""

    def __init__(self) -> None:
        self.found: dict[str, list[str]] = {}

    def add(self, kind: str, example: str) -> None:
        self.found.setdefault(kind, []).append(example)

    def lines(self) -> list[str]:
        out = []
        for kind, examples in self.found.items():
            shown = ", ".join(examples[:SHOWN]) + (" ..." if len(examples) > SHOWN else "")
            out.append(f"{len(examples)} {kind}: {shown}")
        return out


def _paths(text: str) -> list[str]:
    try:
        found = json.loads(text)
    except ValueError:
        return []
    return [str(p) for p in found] if isinstance(found, list) else []


def check(
    shijhon_db: Path,
    navidrome_db: Path,
    files: Path,
    *,
    placeholder_folder: str,
    library_id: int,
) -> Lineup:
    """The copies ``shijhon_db`` and ``navidrome_db`` against the placeholder folder's
    files in ``files`` (the folder itself, as the set or a scratch library holds it)."""
    result = Lineup()
    prefix = placeholder_folder.strip("/") + "/"
    problems, differences = _Named(), _Named()
    with contextlib.closing(sets.open_copy(shijhon_db)) as shijhon:
        rows = shijhon.execute(
            "SELECT p.song_id, p.path, p.track_ref, p.state"
            " FROM placeholders p JOIN releases r ON r.ref = p.release_ref"
        ).fetchall()
        pending = {
            path
            for row in shijhon.execute("SELECT paths FROM pending_placeholders")
            for path in _paths(row[0])
        }
        restoring = set()
        for row in shijhon.execute(
            "SELECT record FROM removed_releases WHERE restoring_at IS NOT NULL"
        ):
            with contextlib.suppress(ValueError, TypeError, AttributeError):
                for placeholder in json.loads(row[0]).get("placeholders", []):
                    restoring.add(str(placeholder.get("path", "")))
    in_flight = pending | restoring

    def wrong(kind: str, row: sqlite3.Row | None, path: str) -> None:
        if row is None and path in in_flight:  # (a file without a row: a start removes it)
            differences.add(f"{kind} (a start takes it out again)", path)
        else:
            problems.add(kind, path)

    recorded = {str(r["path"]): r for r in rows}
    good: list[sqlite3.Row] = []
    for row in rows:
        path = str(row["path"])
        if not path.startswith(prefix) or not sets.valid_relative(path):
            problems.add("placeholders recorded outside the placeholder folder", path)
            continue
        try:
            file = sets.safe_path(files, path[len(prefix) :])
        except sets.SetError:
            problems.add("placeholders whose path leads through a link", path)
            continue
        if not file.is_file() or file.is_symlink():
            wrong("recorded placeholders without their file", row, path)
            continue
        marker = tagging.marker_of(file)
        if marker is None or marker.track != str(row["track_ref"]):
            wrong("files that are not the recorded catalog track's", row, path)
            continue
        if marker.silence != (row["state"] == "placeholder"):
            wrong("files of another kind than recorded (silent or delivered)", row, path)
            continue
        good.append(row)
    for relative in sets.files_in(files) if files.is_dir() else []:
        path = prefix + relative
        if relative.startswith(".staging/") or Path(relative).suffix.lower() not in (
            tagging.DELIVERED_SUFFIXES
        ):
            continue
        if path not in recorded:
            wrong("audio files in the placeholder folder Shijhon has no record of", None, path)
    if good:
        result.placeholder = (str(good[0]["song_id"]), str(good[0]["path"]))
    result.placeholders = len(rows)
    result.checked.append(
        f"{len(good)} of {len(rows)} placeholder(s) recorded by Shijhon have their file,"
        " with the recorded catalog track's markers"
    )
    _navidrome(
        navidrome_db, prefix, recorded, in_flight, library_id, result, wrong, problems,
        differences,
    )  # fmt: skip
    result.problems = problems.lines()
    result.differences = differences.lines()
    return result


def _navidrome(
    navidrome_db: Path,
    prefix: str,
    recorded: dict[str, sqlite3.Row],
    in_flight: set[str],
    library_id: int,
    result: Lineup,
    note: Note,
    problems: _Named,
    differences: _Named,
) -> None:
    with contextlib.closing(sets.open_copy(navidrome_db)) as nd:
        songs = {
            str(r["id"]): r
            for r in nd.execute("SELECT id, path, missing, library_id FROM media_file")
        }
        users = {str(r[0]): str(r[1]) for r in nd.execute("SELECT id, user_name FROM user")}
        admins = [str(r[0]) for r in nd.execute("SELECT user_name FROM user WHERE is_admin")]
        starred = nd.execute(
            "SELECT item_id, user_id FROM annotation WHERE item_type = 'media_file' AND starred"
            " ORDER BY starred_at"
        ).fetchall()
        lists = nd.execute(
            "SELECT id, name, owner_id FROM playlist WHERE COALESCE(rules, '') = '' ORDER BY name"
        ).fetchall()
        entries: dict[str, list[str]] = {}
        for r in nd.execute(
            "SELECT playlist_id, media_file_id FROM playlist_tracks ORDER BY playlist_id, id"
        ):
            entries.setdefault(str(r[0]), []).append(str(r[1]))
    result.reader = admins[0] if admins else ""
    here = {k: s for k, s in songs.items() if int(s["library_id"]) == library_id}
    lined = 0
    for path, row in recorded.items():
        song = songs.get(str(row["song_id"]))
        if song is None:
            note("placeholders Navidrome's database does not have", row, path)
        elif str(song["path"]) != path or int(song["library_id"]) != library_id:
            note("placeholders Navidrome lists at another path or library", row, path)
        elif song["missing"]:
            note("placeholders Navidrome lists as missing", row, path)
        else:
            lined += 1
    result.checked.append(
        f"{lined} of {len(recorded)} placeholder(s) are in Navidrome's database with their"
        " song ID, at their path"
    )
    for song_id, song in here.items():
        path = str(song["path"])
        if path.startswith(prefix) and not song["missing"] and path not in recorded:
            note(
                "songs Navidrome lists in the placeholder folder Shijhon has no record of",
                None,
                f"{path} ({song_id})" if path not in in_flight else path,
            )
    present = [(str(s), str(u)) for s, u in starred if str(s) in songs]
    for song_id, user in present:
        if not songs[song_id]["missing"] and user in users:
            result.favorite = Favorite(song_id, users[user], str(songs[song_id]["path"]))
            break
    absent = len(starred) - len(present)
    gone = sum(1 for s, _ in present if songs[s]["missing"])
    result.checked.append(
        f"{len(present) - gone} of {len(starred)} favorite song(s) are songs Navidrome has"
        f" and lists as present ({gone} of songs it lists as missing)"
    )
    if absent:
        differences.add(
            "favorites of songs Navidrome's database no longer has (Navidrome's own leftovers,"
            " restored as they are)",
            str(absent),
        )
    unknown = [m for ids in entries.values() for m in ids if m not in songs]
    if unknown:
        problems.add("playlist entries of songs Navidrome does not have", unknown[0])
    for row in lists:
        ids = entries.get(str(row["id"]), [])
        if len(ids) > 200:
            result.long_playlists += 1
        if 0 < len(ids) <= 200 and str(row["owner_id"]) in users and all(i in songs for i in ids):
            result.playlist = Playlist(
                str(row["id"]), str(row["name"]), users[str(row["owner_id"])], tuple(ids)
            )
            break
    result.checked.append(
        f"{sum(len(i) for i in entries.values())} playlist entr(ies) in {len(entries)}"
        " playlist(s) are songs Navidrome has"
    )
    owned = [
        (k, str(s["path"]))
        for k, s in here.items()
        if not str(s["path"]).startswith(prefix) and not s["missing"]
    ]
    if owned:
        result.owned = owned[0]

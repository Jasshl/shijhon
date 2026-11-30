"""``shijhon matches``: the albums that need a look and the rest, read without writing."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from shijhon.cli import main
from shijhon.store.db import prepare_database


def _database(tmp_path: Path) -> Path:
    path = tmp_path / "state" / "shijhon.sqlite3"
    prepare_database(path)
    plan = {
        "owned": ["s1", "s2"],
        "release": {"title": "Harbor Lights (Deluxe)", "tracks": [{}] * 12},
        "links": {"x:1": "s1", "x:2": "s2"},
    }
    rows = [
        ("a1", "x.us", "deferred", "x:9", "", "", json.dumps(plan), "Harbor Lights", "Mara"),
        ("a2", "x.us", "review", "x:3", "the release is in the library as another album",
         "x:3,x:4", None, "Tides", "Mara"),
        ("a3", "x.us", "none", None, "no release has every owned track", "", None, "B", "C"),
        ("a4", "x.us", "complete", "x:5", "every track is owned", "", None, "", ""),
        ("a5", "x.us", "kept", None, "an administrator chose not to complete it", "x:6", None,
         "Left", "Mara"),
        ("a6", "x.us", "review", "x:3", "part of Mara - Tides (album a2): shown complete there",
         "x:3", None, "Tides (Remastered)", "Mara"),
    ]  # fmt: skip
    conn = sqlite3.connect(path)
    conn.executemany(
        "INSERT INTO album_matches (album_id, scope, outcome, release_ref, reason,"
        " candidates, plan, title, artist, checked_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
        rows,
    )
    conn.commit()
    conn.close()
    return path


def test_the_report(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _database(tmp_path)
    before = path.stat().st_mtime_ns
    main(["matches", "--database", str(path)])
    out = capsys.readouterr().out
    assert out.startswith("x.us: 6 album(s) checked\n")
    assert (
        "  completed, nothing added yet 1, complete already 1, needing a look 2, not completed 1,"
        " not completed by an administrator's choice 1\n"
    ) in out
    look = out.split("Needing a look:\n")[1].split("\n\n")[0]
    assert look == (
        "  Mara - Tides: the release is in the library as another album [candidates: x:3, x:4]"
    )  # (a part is shown with its album, not as needing a look)
    assert "Not completed by an administrator's choice:\n  Mara - Left:" in out
    assert "Completed" not in out.split("\n", 2)[2]  # only counted
    main(["matches", "--database", str(path), "--all"])
    everything = capsys.readouterr().out
    assert "Not completed:\n  C - B: no release has every owned track" in everything
    assert "Complete already:\n  album a4: every track is owned" in everything
    assert "Completed, nothing added yet:\n  Mara - Harbor Lights: from x:9" in everything
    assert "Parts of another album:\n  Mara - Tides (Remastered): part of" in everything
    assert path.stat().st_mtime_ns == before  # read only


def test_databases_it_cannot_read(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    empty = tmp_path / "empty #1.sqlite3"  # characters a file URI must quote
    sqlite3.connect(empty).execute("PRAGMA user_version = 1").connection.close()
    broken = tmp_path / "broken.sqlite3"
    broken.write_bytes(b"not a database" * 100)
    for path, message in (
        (empty, "no such table: album_matches"),
        (tmp_path / "missing.sqlite3", "no database at"),
        (broken, "cannot read"),
    ):
        with pytest.raises(SystemExit) as stopped:
            main(["matches", "--database", str(path)])
        assert stopped.value.code == 1
        assert message in capsys.readouterr().err


def test_albums_with_songs_added_and_picks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An album with a release in the library has songs added, also under another catalog
    and whatever its match says; an edition Shijhon chose among several is marked."""
    path = _database(tmp_path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO album_matches (album_id, scope, outcome, release_ref, reason, title,"
        " artist, owned_songs, release_tracks, picked, checked_at) VALUES ('a9', 'x.us',"
        " 'filled', 'x:8', 'picked automatically', 'Picked', 'Mara', 2, 12,"
        " 'several plausible editions', 1)"
    )
    conn.execute(
        "INSERT INTO album_matches (album_id, scope, outcome, title, artist, checked_at)"
        " VALUES ('a8', 'x.us', 'none', 'Filled Elsewhere', 'Mara', 1)"
    )
    conn.execute(  # a8 was filled under another catalog
        "INSERT INTO releases (ref, folder, album_id, owned_album_id, title, artist, album_tags,"
        " data, created_at) VALUES ('y:1', 'f', 'a8', 'a8', 'T', 'A', '{}', '{}', 0)"
    )
    conn.commit()
    conn.close()
    main(["matches", "--database", str(path), "--all"])
    out = capsys.readouterr().out
    added = out.split("Completed with songs added:\n")[1].split("\n\n")[0]
    assert "  Mara - Picked: from x:8 (picked among several)" in added
    assert "Mara - Filled Elsewhere" in added
    assert "Filled Elsewhere" not in out.split("Not completed:\n")[1]

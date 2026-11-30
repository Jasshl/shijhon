"""Licenses and credits: which releases are listed, a page at a time, with a credit for
each track that names another artist, read on a connection of its own."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from shijhon.catalog.model import (
    CatalogRef,
    CatalogRelease,
    CatalogTrack,
    ReleaseKind,
    release_data,
)
from shijhon.dashboard import credits
from shijhon.store import Store

pytestmark = pytest.mark.anyio


def release(
    number: int, *, license: str | None = "CC BY 4.0", various: bool = False
) -> CatalogRelease:
    ref = CatalogRef("addonexample", f"r{number:04d}")
    artist = "Various Artists" if various else f"Artist {number:04d}"
    tracks = tuple(
        CatalogTrack(
            CatalogRef("addonexample", f"r{number:04d}t{n}"),
            f"Song {n}",
            f"Guest {n}" if various else artist,
            200_000,
            1,
            n,
            album=ref,
        )
        for n in (1, 2)
    )
    return CatalogRelease(
        ref,
        f"Album {number:04d}",
        artist,
        ReleaseKind.ALBUM,
        "2020",
        tracks,
        license=license,
        license_url="https://creativecommons.org/licenses/by/4.0/" if license else None,
        source_url=f"https://music.example.invalid/r{number:04d}" if license else None,
    )


async def stored(tmp_path: Path, releases: list[CatalogRelease], removing: str = "") -> Store:
    store = await Store.open(tmp_path / "shijhon.db")
    async with store.transaction() as conn:
        for item in releases:
            await conn.execute(
                "INSERT INTO releases (ref, folder, album_id, title, artist, album_tags, data,"
                " created_at, removing_at) VALUES (?, ?, ?, ?, ?, '{}', ?, 0, ?)",
                [
                    str(item.ref),
                    f"folder-{item.ref.id}",
                    f"album-{item.ref.id}",
                    item.title,
                    item.artist,
                    json.dumps(release_data(item)),
                    1.0 if str(item.ref) == removing else None,
                ],
            )
    return store


async def test_releases_with_a_license_are_listed_a_page_at_a_time(tmp_path: Path) -> None:
    licensed = [release(n) for n in range(1, 231)]
    others = [release(n, license=None) for n in range(500, 520)]
    going = release(900)
    store = await stored(tmp_path, [*licensed, *others, going], removing=str(going.ref))
    try:
        first, total = await credits.page_of(store, 1)
        assert total == 230 and len(first) == credits.PER_PAGE == 100
        assert first[0]["title"] == "Album 0001" and first[-1]["title"] == "Album 0100"
        assert first[0] == {
            "title": "Album 0001",
            "artist": "Artist 0001",
            "license": "CC BY 4.0",
            "license_url": "https://creativecommons.org/licenses/by/4.0/",
            "source_url": "https://music.example.invalid/r0001",
            "credit": '"Album 0001" by Artist 0001, CC BY 4.0'
            " (https://creativecommons.org/licenses/by/4.0/)."
            " Source: https://music.example.invalid/r0001",
            "tracks": [],  # every song is the album's artist's
        }
        last, total = await credits.page_of(store, 3)
        assert total == 230 and [item["title"] for item in last][-1] == "Album 0230"
        assert len(last) == 30
        assert await credits.page_of(store, 4) == ([], 230)
    finally:
        await store.close()


async def test_a_compilation_credits_each_track_s_own_artist(tmp_path: Path) -> None:
    store = await stored(tmp_path, [release(1, various=True), release(2)])
    try:
        found, total = await credits.page_of(store, 1)
        assert total == 2
        by_title = {item["title"]: item for item in found}
        assert by_title["Album 0001"]["tracks"] == [
            {"title": "Song 1", "artist": "Guest 1"},
            {"title": "Song 2", "artist": "Guest 2"},
        ]
        assert by_title["Album 0002"]["tracks"] == []
    finally:
        await store.close()


def test_track_credits_read_only_what_is_a_pair() -> None:
    assert credits.track_credits(None) == [] and credits.track_credits("not json") == []
    assert credits.track_credits('[["A", "B"], ["", "C"], [1], "x", ["D", null]]') == [
        {"title": "A", "artist": "B"}
    ]


async def test_every_track_s_own_artist_is_listed_however_many(tmp_path: Path) -> None:
    ref = CatalogRef("addonexample", "big")
    tracks = tuple(
        CatalogTrack(
            CatalogRef("addonexample", f"bigt{n}"), f"Song {n}", f"Guest {n}", 1000, 1, n, album=ref
        )
        for n in range(1, 502)
    )
    big = CatalogRelease(
        ref, "Big", "Various Artists", ReleaseKind.COMPILATION, None, tracks, license="CC0 1.0"
    )
    store = await stored(tmp_path, [big])
    try:
        (found,), _ = await credits.page_of(store, 1)
        assert len(found["tracks"]) == 501
        assert found["tracks"][-1] == {"title": "Song 501", "artist": "Guest 501"}
    finally:
        await store.close()

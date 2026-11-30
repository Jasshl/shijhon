"""Licenses and credits: the library's releases with a declared open license, for every
account.

A release whose catalog names a license (``CatalogRelease.license``: the demo catalog's
music, or any add-on's that says so with the full-catalog extension) is credited here: its
title and artist, every track whose artist is another than the album's (a compilation
names its creators per track), the license as it was declared, and the release's own page
at its source, which holds whatever attribution and notices its uploader wrote. The
license is the declaration of whoever uploaded the release there; neither the source nor
Shijhon verified it, and the page says so. A record rebuilt from the library's files
(``placeholders.recover``) keeps the license and source the files' marker carried, and its
songs' artists come from Shijhon's rows of them.

This page is the full list. In apps, a release's credit is in the tags of the files
Shijhon writes for it (``catalog.model.license_tags``): Navidrome shows their comment as
it shows any file's. Shijhon's own answers to apps carry no license fields, and a song
played before its album is in the library has its artist's name and this page.

The list is read a page at a time on a read-only connection of its own
(``Store.snapshot``), with only the fields shown taken out of each record, and counted for
the summary. Plays, imports and other pages do not wait for the store's writer lock for
it; it shares the store's two such readers with the other reads of the whole library.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from shijhon.catalog.model import CatalogRef, CatalogRelease, ReleaseKind, credit
from shijhon.dashboard.auth import Session
from shijhon.store import Store

if TYPE_CHECKING:
    from shijhon.dashboard.app import Dashboard

PER_PAGE = 100
_LICENSED = "json_extract(data, '$.license') IS NOT NULL AND removing_at IS NULL"
# A page's releases with what is shown of each: the tracks credited to another artist
# than the album's, as [title, artist] pairs.
_PAGE = (
    "SELECT ref, title, artist,"  # noqa: S608 (its one inserted part is the constant above)
    " json_extract(data, '$.title') AS release_title,"
    " json_extract(data, '$.artist') AS release_artist,"
    " json_extract(data, '$.license') AS license,"
    " json_extract(data, '$.license_url') AS license_url,"
    " json_extract(data, '$.source_url') AS source_url,"
    " (SELECT json_group_array(json_array(json_extract(t.value, '$.title'),"
    "   json_extract(t.value, '$.artist')))"
    "  FROM json_each(releases.data, '$.tracks') AS t"
    "  WHERE json_extract(t.value, '$.artist') IS NOT json_extract(releases.data, '$.artist')"
    " ) AS others,"
    # (A record rebuilt from the files has no track list: the songs Shijhon has of it.)
    " (SELECT json_group_array(json_array(p.title, p.artist)) FROM placeholders AS p"
    "  WHERE p.release_ref = releases.ref AND p.artist IS NOT releases.artist"
    " ) AS written"
    f" FROM releases WHERE {_LICENSED}"
    " ORDER BY artist COLLATE NOCASE, title COLLATE NOCASE, ref LIMIT ? OFFSET ?"
)


def json_tracks(others: Any) -> bool:
    """Whether a release's record listed tracks to credit (its record has its tracks)."""
    return isinstance(others, str) and others not in ("", "[]")


def track_credits(others: Any) -> list[dict[str, str]]:
    """The tracks a release credits to another artist than its own, each with its
    creator."""
    try:
        pairs = json.loads(others) if isinstance(others, str) else []
    except ValueError:
        return []
    return [
        {"title": str(pair[0]), "artist": str(pair[1])}
        for pair in pairs
        if isinstance(pair, list) and len(pair) == 2 and pair[0] and pair[1]
    ]


async def page_of(store: Store, page: int) -> tuple[list[dict[str, Any]], int]:
    """One page of the credited releases, and how many there are in all."""
    async with store.snapshot() as conn:
        async with conn.execute(f"SELECT count(*) AS n FROM releases WHERE {_LICENSED}") as cursor:  # noqa: S608
            counted = await cursor.fetchone()
        total = int(counted["n"]) if counted else 0
        async with conn.execute(_PAGE, [PER_PAGE, (page - 1) * PER_PAGE]) as cursor:
            rows = list(await cursor.fetchall())
    found = []
    for row in rows:
        title = str(row["release_title"] or row["title"])
        artist = str(row["release_artist"] or row["artist"])
        release = CatalogRelease(
            CatalogRef.parse(str(row["ref"])),
            title,
            artist,
            ReleaseKind.ALBUM,
            None,
            license=row["license"],
            license_url=row["license_url"],
            source_url=row["source_url"],
        )
        found.append(
            {
                "title": title,
                "artist": artist,
                "license": release.license,
                "license_url": release.license_url,
                "source_url": release.source_url,
                "credit": credit(release),
                "tracks": track_credits(row["others"])
                if json_tracks(row["others"])
                else track_credits(row["written"]),
            }
        )
    return found, total


class Pages:
    def __init__(self, dashboard: Dashboard) -> None:
        self.dashboard = dashboard

    def routes(self) -> list[Route]:
        page = self.dashboard._personal_page(self.page, cache_identity=True)
        return [Route("/collection/credits", page, methods=["GET"])]

    async def page(self, request: Request, session: Session) -> Response:
        store = self.dashboard.store
        try:
            asked = max(1, min(int(request.query_params.get("page", "1")), 100_000))
        except ValueError:
            asked = 1
        releases, total = await page_of(store, asked) if store is not None else ([], 0)
        pages = max(1, -(-total // PER_PAGE))
        if asked > pages and store is not None:  # past the end: the last page
            asked = pages
            releases, total = await page_of(store, asked)

        def link(number: int) -> str:
            return f"{self.dashboard.path}/collection/credits" + (
                f"?page={number}" if number > 1 else ""
            )

        return await self.dashboard._render(
            "credits.html",
            session=session,
            current="collection",
            releases=releases,
            total=total,
            page=asked,
            pages=pages,
            first=(asked - 1) * PER_PAGE + 1,
            previous=link(asked - 1) if asked > 1 else "",
            following=link(asked + 1) if asked < pages else "",
        )

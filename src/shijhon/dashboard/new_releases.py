"""Follow choices, with the newest result of each artist's last release check."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

import anyio
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from shijhon.catalog.base import ARTISTS, CatalogError, search
from shijhon.dashboard.auth import Session
from shijhon.matching.normalize import fold
from shijhon.new_releases import NewReleases
from shijhon.views.additions import nobody
from shijhon.views.entries import album_name
from shijhon.views.ids import CatalogId, artist_id

if TYPE_CHECKING:
    from shijhon.dashboard.app import Dashboard

PAGE = "new-releases"
PAGE_SIZE = 50
SEARCH_RESULTS = 20


async def latest(service: NewReleases, owner: str, username: str) -> dict[str, dict[str, Any]]:
    """One released title per artist, including joint credits and the ones below the cut."""
    saved = {str(r.ref): r for r in await service.releases(owner)}
    if not saved:
        return {}
    shown = {str(r.ref) for r in await service.newest(owner, username)}
    rows = await service.store.fetchall(
        "SELECT artist_id, ref FROM new_releases WHERE owner_id=? ORDER BY release_date DESC, ref",
        [owner],
    )
    found: dict[str, dict[str, Any]] = {}
    for row in rows:
        ident, ref = str(row[0]), str(row[1])
        if ident not in found and ref in saved:
            found[ident] = {"title": album_name(saved[ref]), "shown": ref in shown}
    return found


async def library_artists(service: NewReleases, term: str) -> dict[str, str]:
    if not term:
        return {}
    async with service.store.snapshot() as db:
        cursor = await db.execute(
            "SELECT DISTINCT artist_id, artist FROM collection_tracks"
            " WHERE library_id=? AND present=1 AND artist_id<>'' AND instr(lower(artist),lower(?))"
            " ORDER BY artist COLLATE NOCASE LIMIT ?",
            [service.taste.library_id, term, SEARCH_RESULTS],
        )
        return {str(r[0]): str(r[1]) for r in await cursor.fetchall() if not nobody(r[1])}


class Pages:
    def __init__(self, dashboard: Dashboard) -> None:
        self.dashboard = dashboard

    @property
    def service(self) -> NewReleases | None:
        services = self.dashboard.services
        return services.new_releases if services is not None else None

    def routes(self) -> list[Route]:
        page = self.dashboard._personal_page
        return [
            Route(f"/{PAGE}", page(self.index), methods=["GET"]),
            Route(f"/{PAGE}/follow", page(self.follow), methods=["POST"]),
        ]

    async def index(self, request: Request, session: Session, *, error: str = "") -> Response:
        service, owner = self.service, session.user_id
        status = await service.status(owner) if service is not None else None
        rows: dict[str, dict[str, str]] = {}
        newest: dict[str, dict[str, Any]] = {}
        query = request.query_params.get("q", "").strip()[:200]
        start = request.query_params.get("offset", "0")[:7]
        offset = int(start) if start.isdecimal() else 0
        count = 0
        if service is not None and status is not None and status.enabled:
            await service.seen(owner, session.username)
            choices = await service.follows(owner)
            for person in await service.artists(owner):
                mode = choices.get(person.artist_id, ("", "auto"))[1]
                rows[person.artist_id] = dict(name=person.name, reason=person.reason, mode=mode)
            for ident, (name, mode) in choices.items():
                rows.setdefault(ident, dict(name=name, reason="", mode=mode))
            count = sum(row["mode"] != "never" for row in rows.values())
            newest = await latest(service, owner, session.username)
            if query:
                rows = {k: v for k, v in rows.items() if fold(query) in fold(v["name"])}
                matches = await library_artists(service, query)
                if service.catalog:
                    try:
                        with anyio.fail_after(5):
                            result = await search(service.catalog, query, SEARCH_RESULTS, ARTISTS)
                        for artist in result.artists[:SEARCH_RESULTS]:
                            if not nobody(artist.name):
                                matches[artist_id(artist.ref)] = artist.name
                    except (CatalogError, TimeoutError):
                        error = "The catalog didn't answer. Showing matches from your library."
                for ident, name in matches.items():
                    rows.setdefault(ident, dict(name=name, reason="Not followed", mode="auto"))
        return await self.dashboard._render(
            "new_releases.html",
            session=session,
            current="discovery",
            error=error,
            started=service is not None,
            available=service is not None and service.available,
            status=status,
            artists=list(rows.items())[offset : offset + PAGE_SIZE],
            artist_count=count,
            latest=newest,
            query=query,
            previous=max(0, offset - PAGE_SIZE) if offset else None,
            following=offset + PAGE_SIZE if offset + PAGE_SIZE < len(rows) else None,
            days=service.days if service is not None else 0,
        )

    async def follow(self, request: Request, session: Session) -> Response:
        service, owner = self.service, session.user_id
        form = request.state.form
        wanted = form.get("follow", "")
        if service is not None and wanted == "off":
            await service.turn_off(owner)
        elif service is not None and wanted == "on" and service.available:
            await service.turn_on(owner, session.username)
        elif service and wanted in {"auto", "always", "never"}:
            ident = form.get("artist", "")
            try:
                if not (await service.status(owner)).enabled:
                    raise ValueError
                # Resolve the name from this account's choices or the source it searched.
                name = (await service.follows(owner)).get(ident, ("", ""))[0]
                if not name:
                    name = next(
                        (a.name for a in await service.artists(owner) if a.artist_id == ident), ""
                    )
                if not name:
                    cid = CatalogId.parse(ident)
                    catalog = service.catalog
                    if cid and cid.kind == "ar" and catalog and cid.ref.catalog == catalog.key:
                        with anyio.fail_after(5):
                            name = (await catalog.artist(cid.ref.id)).name
                    else:
                        row = await service.store.fetchone(
                            "SELECT artist FROM collection_tracks WHERE library_id=?"
                            " AND artist_id=? AND present=1 LIMIT 1",
                            [service.taste.library_id, ident],
                        )
                        name = str(row[0]) if row else ""
                if not name or nobody(name):
                    raise ValueError
                await service.follow(owner, ident, name, wanted, source="dashboard")
                if form.get("origin") == "catalog":
                    return self.dashboard._see(
                        "/collection/catalog?"
                        + urlencode(
                            {
                                "artist": ident,
                                "q": form.get("q", "")[:200],
                                "offset": form.get("offset", "")[:8],
                            }
                        )
                    )
            except (CatalogError, TimeoutError, ValueError):
                return await self.index(request, session, error="Choose an artist again.")
        return self.dashboard._see(f"/{PAGE}")

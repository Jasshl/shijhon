"""Browse the signed-in listener's published discovery mixes."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import anyio
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from shijhon.dashboard.auth import Session
from shijhon.dashboard.core import Flash
from shijhon.playlists.editions import PAGE, history, keep, restore
from shijhon.playlists.model import Definition, PlaylistError

if TYPE_CHECKING:
    from shijhon.dashboard.playlists import Pages as Playlists
    from shijhon.playlists.service import Playlists as Service


async def current(service: Service, mix: dict[str, Any]) -> dict[str, Any] | None:
    rows = await history(service, mix, current_only=True)
    return rows[0] if rows else None


class Pages:
    def __init__(self, playlists: Playlists) -> None:
        self.playlists = playlists
        self.dashboard = playlists.dashboard

    def routes(self) -> list[Route]:
        return [
            Route(
                "/playlists/{mix}/editions",
                self.dashboard._personal_page(self.editions),
                methods=["GET", "POST"],
            )
        ]

    async def editions(self, request: Request, session: Session) -> Response:
        ident = request.path_params["mix"]
        error = ""
        try:
            service = self.playlists.service
            mix = await service.repo.mix(ident, session.user_id)
            definition = Definition.model_validate_json(mix["definition"])
            if definition.mode != "discovery":
                raise PlaylistError("Only discovery mixes have editions here.")
            if request.method == "POST":
                form = request.state.form
                connection = await self.playlists.owned_connection(session)
                run = form.get("run", "")
                with anyio.fail_after(service.settings.run_seconds):
                    if form.get("action") == "keep":
                        name = await keep(service, connection, ident, run)
                        self.dashboard._remember(
                            session,
                            Flash(page="editions", words=f"Saved “{name}” in your music apps."),
                        )
                        return self.dashboard._see(f"/playlists/{ident}/editions")
                    if form.get("action") == "restore":
                        await restore(service, connection, ident, run, form.get("current", ""))
                        return self.dashboard._see(f"/playlists/{ident}")
                    raise PlaylistError("Choose an edition to keep or restore.")
        except (PlaylistError, TimeoutError) as exc:
            if isinstance(exc, TimeoutError):
                error = "Navidrome took too long to reply. Check this edition again."
            else:
                error = str(exc)
            # Never render another account's edition list on an invalid request.
            if request.method != "POST":
                return await self.playlists.render(session, error=error)
            self.dashboard._remember(session, Flash(page="editions", words=error, tone="error"))
            return self.dashboard._see(f"/playlists/{ident}/editions")
        value = request.query_params.get("offset", "")
        offset = int(value) if value.isdecimal() and len(value) <= 8 else 0
        chosen = request.query_params.get("show")
        if chosen and not value:
            # Links from listening history keep working after the next refresh.
            row = await service.repo.store.fetchone(
                "SELECT COUNT(*) FROM playlist_runs r JOIN playlist_runs chosen"
                " ON chosen.mix=r.mix AND chosen.id=? AND chosen.state='published'"
                " WHERE r.mix=? AND r.state='published'"
                " AND (r.created,r.id) > (chosen.created,chosen.id)",
                [chosen, ident],
            )
            if row:
                offset = (row[0] // PAGE) * PAGE
        editions = await history(service, mix, offset)
        live = await current(service, mix) if offset else (editions[0] if editions else None)
        shown = next((e for e in editions[:PAGE] if e["id"] == chosen), None)
        return await self.dashboard._render(
            "editions.html",
            session=session,
            current="discovery",
            notice=self.dashboard._flash_for(session, "editions"),
            mix=mix,
            definition=definition,
            editions=editions[:PAGE],
            live=live,
            shown=shown,
            offset=offset,
            newer=max(0, offset - PAGE) if offset else None,
            older=offset + PAGE if len(editions) > PAGE else None,
        )

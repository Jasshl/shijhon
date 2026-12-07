"""Albums with a joined artist name: an administrator confirms the split Shijhon proposes
for an album the artist lists' album pass holds because no source confirmed its separate
artists (``ArtistLists.proposals``; owner, 2026-12-06: advanced, so out of the way).

The Catalog page links here from a fold at its end, only while there are such albums;
nothing else does. Each album shows its title, its artist text and the proposed names, in
the text's order, with one button: the album is then listed in the background as the album
pass lists one (``ArtistLists.confirm``), and the page says how it went. The list is read
from Shijhon's own records, and only the albums of the page shown are asked of Navidrome
(their titles, and whether they still show the joined text).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import anyio
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from shijhon.artist_lists.repair import ArtistLists, Confirmed
from shijhon.dashboard.auth import Session
from shijhon.dashboard.core import Flash, printable

if TYPE_CHECKING:
    from shijhon.dashboard.app import Dashboard

log = logging.getLogger(__name__)

PAGE = "joined-artists"
PER_PAGE = 20
KEPT = 20  # finished confirmations whose outcome the page shows, the latest
KEPT_SECONDS = 3600.0


@dataclass
class Job:
    album_id: str
    title: str
    artist: str
    names: tuple[str, ...]
    at: float
    result: Confirmed | None = None  # None while it is written


def names_text(names: tuple[str, ...] | list[str]) -> str:
    """Names as a sentence lists them: "A, B and C"."""
    if len(names) < 2:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def outcome(job: Job) -> tuple[str, str]:
    """What a confirmation did, in a sentence, and its tone."""
    result, title = job.result, f"“{job.title}”" if job.title else "The album"
    if result is None:
        return (
            f"{title} is being listed under each of its artists. Reload the page to see how it"
            " went.",
            "info",
        )
    if result.state == "written":
        return f"{title} is listed under {names_text(job.names)}.", "ok"
    if result.state == "stale":
        return (
            f"{title} was not changed: it no longer shows the joined name as it did, or artist"
            " lists were turned off. The next check looks at it again.",
            "warn",
        )
    if result.reason == "not_allowed":
        return (
            f"{title} is listed under each artist in Shijhon's own songs and your imports. Its"
            " songs in your music folder follow once “Also fix files in your music folder” is"
            " on.",
            "warn",
        )
    given = (
        f"{result.given} song{'s' if result.given != 1 else ''} got the list now; "
        if result.given
        else ""
    )
    return (
        f"{title} is not finished: {given}the others are given it by a later check"
        f" ({result.reason or 'not possible now'}).",
        "warn",
    )


class Pages:
    def __init__(self, dashboard: Dashboard) -> None:
        self.dashboard = dashboard
        self.jobs: dict[str, Job] = {}

    def routes(self) -> list[Route]:
        page = self.dashboard._page
        return [
            Route("/catalog/joined-artists", page(self.page), methods=["GET"]),
            Route("/catalog/joined-artists/confirm", page(self.confirm), methods=["POST"]),
        ]

    def _lists(self) -> ArtistLists | None:
        services = self.dashboard.services
        return services.artist_lists if services is not None else None

    def _recent(self) -> list[Job]:
        """The confirmations under way, and the latest finished ones (``KEPT``, each for
        ``KEPT_SECONDS``); one under way is never dropped."""
        now = time.time()
        finished = sorted(
            (k for k, j in self.jobs.items() if j.result is not None), key=lambda k: self.jobs[k].at
        )
        kept = set([k for k in finished if now - self.jobs[k].at <= KEPT_SECONDS][-KEPT:])
        for key in finished:
            if key not in kept:
                del self.jobs[key]
        return list(reversed(self.jobs.values()))

    async def page(self, request: Request, session: Session) -> Response:
        lists = self._lists()
        try:
            asked = max(1, min(int(request.query_params.get("page", "1")), 100_000))
        except ValueError:
            asked = 1
        proposals = await lists.proposals() if lists is not None else []
        writing = {j.album_id for j in self.jobs.values() if j.result is None}
        pages = max(1, -(-len(proposals) // PER_PAGE))
        asked = min(asked, pages)
        shown = proposals[(asked - 1) * PER_PAGE : asked * PER_PAGE]
        titles: dict[str, str | None] = {}

        async def title(album_id: str, artist: str, names: tuple[str, ...]) -> None:
            assert lists is not None
            titles[album_id] = await lists.shown(album_id, artist, names)

        async with anyio.create_task_group() as group:
            for proposal in shown:
                group.start_soon(title, proposal.album_id, proposal.artist, proposal.names)
        albums: list[dict[str, Any]] = [
            {
                "id": p.album_id,
                "title": titles[p.album_id],
                "artist": p.artist,
                "names": list(p.names),
                "writing": p.album_id in writing,
            }
            for p in shown
            if titles.get(p.album_id) is not None
        ]

        def link(number: int) -> str:
            return f"{self.dashboard.path}/catalog/joined-artists" + (
                f"?page={number}" if number > 1 else ""
            )

        return await self.dashboard._render(
            "joined_artists.html",
            session=session,
            current="catalog",
            flash=self.dashboard._flash_for(session, PAGE),
            enabled=lists is not None and lists.enabled and not lists.report,
            albums=albums,
            total=len(proposals),
            page=asked,
            pages=pages,
            previous=link(asked - 1) if asked > 1 else "",
            following=link(asked + 1) if asked < pages else "",
            results=[(job, *outcome(job)) for job in self._recent()],
        )

    async def confirm(self, request: Request, session: Session) -> Response:
        """The split shown for one album, confirmed: listed in the background."""
        form: dict[str, str] = request.state.form
        # (Not shortened: a text ``names.split`` cuts is at most ``SPLIT_TEXT`` long, and
        # anything else is no album offered.)
        album_id, artist = form.get("album", ""), form.get("artist", "")
        try:
            back = max(1, min(int(form.get("page", "1")), 100_000))
        except ValueError:
            back = 1
        where = "/catalog/joined-artists" + (f"?page={back}" if back > 1 else "")
        lists = self._lists()

        def note(words: str, tone: str = "info") -> Response:
            self.dashboard._remember(session, Flash(PAGE, words=words, tone=tone))
            return self.dashboard._see(where)

        if lists is None:
            return note("Artist lists are not running.", "error")
        offered = next(
            (p for p in await lists.proposals() if (p.album_id, p.artist) == (album_id, artist)),
            None,
        )
        if offered is None:
            return note("That album is no longer offered; nothing was changed.", "error")
        running = self.jobs.get(album_id)
        if running is not None and running.result is None:
            return self.dashboard._see(where)
        job = Job(album_id, form.get("title", "")[:300], artist, offered.names, time.time())

        async def work() -> None:
            try:
                job.result = await lists.confirm(album_id, artist)
            except Exception as exc:
                log.warning("dashboard: an album's confirmed artists not written: %s", exc)
                job.result = Confirmed("failed", type(exc).__name__, offered.names, job.title)
            job.title = job.result.title or job.title
            job.at = time.time()

        self.jobs.pop(album_id, None)
        self.jobs[album_id] = job
        log.info(
            "dashboard: %s confirmed the artists of album %s", printable(session.username), album_id
        )
        if not self.dashboard.host.try_spawn(work):
            job.result = Confirmed("stale", "stopping")
            return note("Shijhon is stopping; nothing was changed.", "error")
        return self.dashboard._see(where)

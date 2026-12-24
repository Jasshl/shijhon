"""Search catalog, on the Collection page: catalog albums found by name, an album's track
list, and "Add to my library" - for every account, also in apps that cannot search the
catalog themselves.

Adding goes through the engine agents add with (``agents/library.py``), as the account's
own request: each album through the commits, with their refusals and the daily cap on
adding, accepted once under the form's key (a form sent twice adds once), and its outcome
kept and shown. The signed-in session is what authorizes the request; the work that goes on
after it stands while the account's saved sign-in does.
"""

from __future__ import annotations

import logging
import secrets
from contextlib import suppress
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

import anyio
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from shijhon.agents.library import OWNER, REASONS, UNFINISHED, LibraryAdditions, release_item
from shijhon.catalog.base import CatalogError, PartialReleases
from shijhon.catalog.editions import dedupe_editions, merge_twins
from shijhon.catalog.model import CatalogRelease, CatalogTrack, Twins, credit
from shijhon.dashboard.auth import Session
from shijhon.dashboard.core import printable
from shijhon.playlists.model import PlaylistError, UpstreamUnavailable
from shijhon.playlists.requests import RequestError
from shijhon.views.additions import nobody
from shijhon.views.entries import album_name
from shijhon.views.ids import album_id, song_id

if TYPE_CHECKING:
    from shijhon.dashboard.app import Dashboard

log = logging.getLogger(__name__)

RESULTS = 12  # per kind
ARTIST_PAGE = 48
GROUPS = {"album": "Albums", "ep": "EPs", "single": "Singles", "compilation": "Compilations"}
KINDS = {"album": "Album", "single": "Single", "ep": "EP", "compilation": "Compilation"}
OUTCOMES = {
    "added": "Added to your library.",
    "already_in_library": "It was in the library already, and is in yours now.",
    "pending": "Being added.",
}
BUSY = "Albums you asked for earlier are still being added. Wait for them, then add this one."
NO_SIGN_IN = "Shijhon has no saved sign-in for your account. Sign out and sign in again."
NO_ANSWER = (
    "Navidrome did not answer, so your sign-in could not be checked. Nothing was added;"
    " try again in a moment."
)


def _clock(seconds: int) -> str:
    return f"{seconds // 60}:{seconds % 60:02d}"


def song_view(track: CatalogTrack, release: CatalogRelease | None = None) -> dict[str, Any]:
    return {
        "id": song_id(track.ref),
        "disc": track.disc,
        "number": track.number,
        "title": track.title,
        "artist": track.artist or (release.artist if release else ""),
        "album": album_name(release) if release else track.album_title or "",
        "release": str(release.ref if release else track.album or ""),
        "album_id": album_id(track.album) if track.album else "",
        "duration": track.seconds,
        "length": _clock(track.seconds),
        "isrc": track.isrc or "",
        "explicit": track.explicit,
        "clean": track.clean,
    }


def album_view(release: CatalogRelease) -> dict[str, Any]:
    """A catalog album with its tracks, for the page."""
    return {
        "id": album_id(release.ref),
        "title": album_name(release),
        "artist": release.artist,
        "kind": KINDS.get(release.kind.value, "Album"),
        "date": release.release_date or "",
        "label": release.label or "",
        "incomplete": release.incomplete,
        "license": release.license,
        "license_url": release.license_url,
        "source_url": release.source_url,
        "credit": credit(release),
        "discs": len({track.disc for track in release.tracks}),
        "length": _clock(sum(track.seconds for track in release.tracks)),
        "tracks": [song_view(track, release) for track in release.tracks],
    }


class Pages:
    def __init__(self, dashboard: Dashboard) -> None:
        self.dashboard = dashboard

    def routes(self) -> list[Route]:
        page = self.dashboard._personal_page
        return [
            Route("/collection/catalog", page(self.search), methods=["GET"]),
            Route("/collection/catalog/add", page(self.add), methods=["POST"]),
        ]

    @property
    def adder(self) -> LibraryAdditions | None:
        return getattr(self.dashboard.services, "library_additions", None)

    def _href(self, **params: str) -> str:
        # (The dashboard's public path, behind a path prefix too.)
        return f"{self.dashboard.path}/collection/catalog?" + urlencode(
            {k: v for k, v in params.items() if v}
        )

    async def _artist(
        self, adder: LibraryAdditions, session: Session, ident: str, offset: int
    ) -> dict[str, Any]:
        """Browse this catalog identity, including releases the listener already has."""
        cid = adder.artist(ident)
        catalog, _ = adder.catalog()
        try:
            with anyio.fail_after(10):
                artist = await catalog.artist(cid.ref.id)
                releases = await catalog.artist_releases(cid.ref.id)
        except CatalogError as exc:
            raise adder.unavailable(exc) from None
        except TimeoutError:
            raise UpstreamUnavailable("The artist's releases took too long to load.") from None
        twins = adder.additions.twins if adder.additions else Twins.EXPLICIT
        cards = await anyio.to_thread.run_sync(lambda: dedupe_editions(releases, twins=twins))
        cards.sort(key=lambda r: r.release_date or "", reverse=True)
        groups: dict[str, list[dict[str, Any]]] = {label: [] for label in GROUPS.values()}
        for card in cards[offset : offset + ARTIST_PAGE]:
            groups[GROUPS[card.kind.value]].append(release_item(card))
        songs = []
        if not offset and not isinstance(releases, PartialReleases):
            # Top songs are optional. A missing ranking must not hide a discography.
            with suppress(CatalogError), anyio.move_on_after(2):
                tracks = await catalog.top_songs(cid.ref.id, 5)
                songs = [song_view(t) for t in merge_twins(tracks[:5], twins)]
        follow = None
        news = getattr(self.dashboard.services, "new_releases", None)
        if news and not nobody(artist.name) and (await news.status(session.user_id)).enabled:
            follow = (await news.follows(session.user_id)).get(ident, ("", "auto"))[1]
        return dict(
            id=ident,
            name=artist.name,
            groups=groups,
            songs=songs,
            follow=follow,
            partial=isinstance(releases, PartialReleases),
            count=len(cards),
        )

    async def search(
        self, request: Request, session: Session, *, error: str = "", status_code: int = 200
    ) -> Response:
        params = request.query_params
        term = " ".join(params.get("q", "").split())[:200]
        opened, added = params.get("album", ""), params.get("added", "")
        artist = params.get("artist", "")[:301]
        start = params.get("offset", "")
        offset = int(start) if start.isdecimal() and len(start) <= 8 else 0
        person = None
        adder = self.adder
        ready, found, album = False, None, None
        in_library = False
        # How an addition went is the account's own record: read first and by itself,
        # so that it shows whatever the catalog answers now (an album no longer found, a
        # catalog that is down or another one).
        result = await self._result(adder, session, added) if adder and added else None
        try:
            if adder is None:
                raise RequestError("Shijhon is starting. Try again shortly.")
            catalog, commits = adder.catalog()  # (or what is missing)
            ready = True
            if params.get("part") == "progress":
                pass  # the progress script's read: only the addition's part is replaced
            elif opened:  # (an opened album is not searched for again)
                cid = adder.album(opened)
                try:
                    album = album_view(await catalog.album(cid.ref.id))
                except CatalogError as exc:
                    raise adder.unavailable(exc) from None
                in_library = await commits.materialized.album(cid.ref) is not None
            elif artist:
                person = await self._artist(adder, session, artist, offset)
            elif term:
                found = await adder.search(term, RESULTS, include_songs=True)
                found["songs"] = [song_view(song) for song in found["songs"]]
        except PlaylistError as exc:
            error = error or _plain(str(exc))
        cap = getattr(self.dashboard.services, "daily_cap", None)
        standing = (
            await cap.standing(session.user_id, admin=session.is_admin)
            if cap is not None and session.user_id
            else None
        )
        live = bool(result and result["running"])
        origin = {"q": term}
        if artist:
            origin.update(artist=artist, offset=str(offset))
        songs = (person or found or {}).get("songs", [])
        for song in songs:
            if song["album_id"]:
                song["href"] = self._href(**origin, album=song["album_id"])
        if person:
            for group in person["groups"].values():
                for card in group:
                    card["href"] = self._href(**origin, album=card["album_id"])
        return await self.dashboard._render(
            "catalog_search.html",
            session=session,
            current="collection",
            status_code=status_code,
            ready=ready,
            term=term,
            found=found,
            album=album,
            person=person,
            origin=origin,
            previous=self._href(q=term, artist=artist, offset=str(max(0, offset - ARTIST_PAGE)))
            if person and offset
            else "",
            following=self._href(q=term, artist=artist, offset=str(offset + ARTIST_PAGE))
            if person and offset + ARTIST_PAGE < person["count"]
            else "",
            in_library=in_library,
            result=result,
            live=live,
            error=error,
            standing=standing,
            request_key=secrets.token_hex(16),
            links={
                item["album_id"]: self._href(q=term, album=item["album_id"])
                for item in (found or {}).get("albums", [])
            },
            artist_links={
                item["artist_id"]: self._href(q=term, artist=item["artist_id"])
                for item in (found or {}).get("artists", [])
            },
            back=self._href(**origin) if opened else self._href(q=term),
        )

    async def _result(
        self, adder: LibraryAdditions, session: Session, ident: str
    ) -> dict[str, Any] | None:
        """One of the account's own additions, as the page says it."""
        try:
            status = await adder.status(session.user_id, OWNER, ident)
        except RequestError:
            return None  # another account's, an agent's, or one no longer kept
        releases = []
        for item in status["releases"]:
            state = item.get("state", "")
            reason = item.get("reason", "")
            releases.append(
                {
                    "title": item.get("title", ""),
                    "artist": item.get("artist", ""),
                    "ok": state in ("added", "already_in_library"),
                    "pending": state == "pending",
                    "words": OUTCOMES.get(state)
                    or item.get("detail")
                    or REASONS.get(reason, "It was not added."),
                }
            )
        return {
            "running": status["state"] in UNFINISHED,
            "stopped": status.get("stopped_because", ""),
            "releases": releases,
            "added": any(item["ok"] for item in releases),
        }

    async def add(self, request: Request, session: Session) -> Response:
        """ "Add to my library": the album is accepted for the account under the form's
        key, and the page shows how it went (it waits a few seconds for the worker)."""
        form: dict[str, str] = request.state.form
        term, opened = form.get("q", ""), form.get("album_id", "")
        adder, playlists = self.adder, getattr(self.dashboard.services, "playlists", None)
        scope = dict(request.scope)
        params = {"q": term, "album": opened}
        if form.get("artist"):
            params.update(artist=form["artist"][:301], offset=form.get("offset", "")[:8])
        scope["query_string"] = urlencode(params).encode()
        shown = Request(scope, request.receive)

        async def refuse(message: str, status_code: int = 400) -> Response:
            return await self.search(shown, session, error=message, status_code=status_code)

        if adder is None or playlists is None:
            return await refuse("Shijhon is starting. Try again shortly.", 503)
        try:
            cid = adder.album(opened)
            # The account's saved sign-in, checked with Navidrome, is what the work that
            # follows acts with - taken up only while this request's own session is still
            # signed in: a session that a newer sign-in ended (a password change) takes up
            # nothing of that sign-in, here and where the request is accepted.
            guard = self.dashboard.still_signed_in(session)
            try:
                await playlists.connection(session.user_id, guard=guard)
            except UpstreamUnavailable:
                return await refuse(NO_ANSWER, 503)
            except RequestError:
                raise
            except PlaylistError:
                return await refuse(NO_SIGN_IN)
            canonical = adder.canonical([str(cid)], "", ["album"], 1)
            items = [{"album_id": str(cid), "state": "pending"}]
            async with playlists.changing():
                ident, created = await adder.accept(
                    session.user_id, OWNER, form.get("key", ""), canonical, items, guard=guard
                )
        except RequestError as exc:
            return await refuse(BUSY if exc.status == 409 else _plain(str(exc)), exc.status)
        except PlaylistError as exc:
            return await refuse(_plain(str(exc)))
        if created:
            log.info(
                "dashboard: %s asked for a catalog album to be added to their library",
                printable(session.username),
            )
        await adder.settled(session.user_id, OWNER, ident)
        return self.dashboard._see("/collection/catalog?" + urlencode({**params, "added": ident}))


def _plain(message: str) -> str:
    """An engine's message without what it tells agents alone."""
    if "artist_id" in message:
        return "Choose an artist from a catalog search on this page."
    for tool in ("search_catalog", "get_new_releases", "get_library_addition"):
        if tool in message:
            return "Open the album from a catalog search on this page."
    return message

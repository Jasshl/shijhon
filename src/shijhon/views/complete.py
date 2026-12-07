"""Owned albums shown complete from their first view.

``getAlbum`` (JSON and XML) for an owned album that a matched release completes and
that is not filled yet: Navidrome's answer, with the release's missing tracks added as
catalog songs of this album (``sh.tr`` IDs; the album's ID, name, cover and year), among
the owned songs in the release's disc and track order. The album's ``songCount`` and
``duration`` become the complete album's: the one documented change to an answer about an
owned item. The owned songs' entries and every other field stay Navidrome's. Nothing is
written: the album is filled on the first action on it or one of those songs
(``views/commits.py``), and by nothing else (``fill/fills.py``).

The same album in lists - ``getArtist``, ``search3``, ``getAlbumList2``, ``getStarred2``
(JSON and XML; the ID3 methods, whose albums open with ``getAlbum``) - carries the
same complete ``songCount`` and ``duration`` (clients file an album with few songs under
singles), from a local lookup of the saved plans; its name, type, year and everything else
stay Navidrome's. Only while the list counts exactly the songs the plan links: an album whose
songs changed since keeps Navidrome's counts. ``getAlbumList2`` and ``search3`` list the
selected library (``collection/visibility.py``): which albums, their order, paging and
``X-Total-Count`` stay the selection's, and an album carries the plan's counts there only
while its original songs (not added by Shijhon), as the library index has them, are the
plan's owned songs, all selected; else its selected counts. Once filled, such an album
listed with all of its original songs has Navidrome's whole-album counts there, its
placeholders unselected (``collection/query_index.py``).

The folder methods answer the same, in their form (Navidrome 0.65.0 builds them from the
same albums and songs): ``getMusicDirectory`` of such an album is its directory with the
missing tracks among its songs and the complete ``songCount`` (its ``duration`` too where
Navidrome gives one), and ``getAlbumList``, ``getStarred`` and ``search2`` carry the
complete counts as their ID3 twins do, and an artist's directory as ``getArtist`` does -
it lists the selected library, so there an album carries them under the same condition
as in a selected list (its original songs asked of the library index for the albums
shown complete only).

A catalog album ID of a release matched to an owned album opens that album. A match that
is not ready within the open budget (a slow or unavailable catalog) leaves Navidrome's
answer as it is, and the reason is logged. A view writes nothing in any format (XML
views too); JSONP and HEAD requests get Navidrome's own answer (a selected list: the
selection's), nothing looked at.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from shijhon.fill.fills import Decision, Fills
from shijhon.proxy.app import Forward, Handler, HandlerResult, RequestContext
from shijhon.proxy.auth import Caller, CheckFailed
from shijhon.proxy.params import RestCall
from shijhon.proxy.upstream import Upstream
from shijhon.views.answers import (
    KEPT_DIRECTORY,
    LibraryAnswer,
    accepts_gzip,
    captured,
    library_answer,
)
from shijhon.views.entries import each, owned_album_song, seconds
from shijhon.views.ids import CatalogId, song_id
from shijhon.views.library_artists import LibraryArtists
from shijhon.views.virtual import rewrite

log = logging.getLogger(__name__)
# Album lists (method -> its answer's key) whose owned albums shown complete carry the
# complete album's counts.
LISTS: dict[str, str] = {
    "getArtist": "artist",
    "search3": "searchResult3",
    "getAlbumList2": "albumList2",
    "getStarred2": "starred2",
    # ... and their folder twins.
    "search2": "searchResult2",
    "getAlbumList": "albumList",
    "getStarred": "starred",
    "getMusicDirectory": "directory",  # (an artist's: its children are albums)
}
# What marks an album among a directory's children, in JSON and in XML: a directory
# without one (an album's, of songs) is not read for counts.
_ALBUM_CHILD = (b'"isDir":true', b'isDir="true"')
# An album's view (method -> its answer's element and its songs' key).
VIEWS: dict[str, tuple[str, str]] = {
    "getAlbum": ("album", "song"),
    "getMusicDirectory": ("directory", "child"),
}


class CompleteAlbums:
    def __init__(
        self, fills: Fills, upstream: Upstream, *, library_artists: LibraryArtists | None = None
    ) -> None:
        self.fills = fills
        self.upstream = upstream
        self.library_artists = library_artists

    def wrap(self, inner: Handler | None) -> Handler:
        """``getAlbum`` and ``getMusicDirectory``: owned albums shown complete, the rest
        as ``inner`` answers them (catalog albums' virtual views, artists' directories) or
        Navidrome."""

        async def handle(call: RestCall, ctx: RequestContext) -> HandlerResult:
            try:
                if call.name == "getMusicDirectory":
                    return await self._directory(call, ctx, inner)
                result = await self._view(call, ctx)
            except CheckFailed:  # no verdict on the credentials: the proxy's error
                raise
            except Exception as exc:  # the album opens as Navidrome has it
                log.warning("album view failed: %s", type(exc).__name__)
                result = None
            if result is not None:
                return result
            return await inner(call, ctx) if inner is not None else None

        return handle

    async def _directory(
        self, call: RestCall, ctx: RequestContext, inner: Handler | None
    ) -> HandlerResult:
        """``getMusicDirectory``: the caller is checked before anything is looked up, and
        an ID is an album's only when the caller's own directory answer says so - an
        artist's directory never reaches the album matcher. That answer, read once, is
        kept for the artist's additions (``KEPT_DIRECTORY``) and is the reply when nothing
        is looked up. An album that may be completed is read again after its decision
        (which can wait for the catalog): what is sent is what the caller may read then,
        as for ``getAlbum``. A catalog album ID matched to an owned album opens that
        album."""

        async def rest() -> HandlerResult:
            return await inner(call, ctx) if inner is not None else None

        cid = CatalogId.parse(call.get("id") or "")
        if (cid is not None and cid.kind != "al") or call.fmt == "jsonp" or ctx.head:
            return await rest()
        caller = await ctx.caller()
        if caller is None:
            return await rest()  # Navidrome's own credential error
        if cid is not None:
            result = await self._view(call, ctx)  # (the caller is known: one query)
            return result if result is not None else await rest()
        answer = await library_answer(self.upstream, call, caller=caller)
        if answer is None:
            return await rest()
        found = await answer.parsed("directory")
        children = found[1].get("child") if found is not None else None
        rows = children if isinstance(children, list) else []
        album = (
            found is not None
            and "parent" in found[1]
            and not any(isinstance(row, dict) and row.get("isDir") for row in rows)
        )
        if not album:
            ctx.kept[KEPT_DIRECTORY] = answer  # an artist's (or an error): as it is read
            result = await rest()
            return result if result is not None else answer.reply(compress=accepts_gzip(call))
        album_id = call.get("id") or ""
        if not await self.fills.viewable(album_id):
            return answer.reply(compress=accepts_gzip(call))
        # (Not the answer read before the decision: access may have changed meanwhile.)
        return await self._completed(call, caller, album_id, None, None)

    def wrap_list(self, method: str, inner: Handler | None) -> Handler:
        """An album list (``LISTS``): as ``inner`` answers it (catalog additions) or
        Navidrome, with the complete counts of owned albums shown complete. Navidrome's own
        answer being "ok" is the credential check: a failed one is passed on as it came."""
        key = LISTS[method]

        async def handle(call: RestCall, ctx: RequestContext) -> HandlerResult:
            try:
                result = await inner(call, ctx) if inner is not None else None
            except Exception as exc:  # Navidrome's answer, then
                log.warning("%s failed: %s", call.name, type(exc).__name__)
                result = None
            if call.fmt == "jsonp" or ctx.head:
                return result
            plain = getattr(result, "plain", None)
            if key == "directory" and plain is not None and not _lists_albums(plain):
                return result  # an album's directory, as it came: nothing read again
            if method in ("search2", "search3") and call.get("albumCount") == "0":
                return result  # no album entries: nothing to count
            # Whether any album is shown complete is a flag of the installation, kept a few
            # seconds: known to be no, a list has nothing to count and needs no caller (the
            # music gate stays lazy, ``tests/unit/test_lazy_music_gate.py``). Not known, it
            # is asked of the database only for an accepted caller.
            if self.fills.any_shown_known() is False:
                return result
            # Current credentials and library grant before anything is looked up.
            caller = await ctx.caller()
            if caller is None or not await self.fills.any_shown():
                return result
            # A ready reply of the selected library (catalog additions to a search): sent
            # as it came unless a count changes, also a refusal's encoded bytes and headers.
            unchanged: HandlerResult = None
            if isinstance(result, Forward | None):
                if ctx.refusal is not None:
                    return result  # Navidrome refused the credentials: its answer
                answer = await library_answer(
                    self.upstream, result.call if result else call, caller=caller
                )
                if answer is None:
                    return result  # Navidrome unreachable: the forward says so
            else:
                if getattr(result, "selected_view", False):
                    unchanged = result
                answer = await captured(result)
            try:
                document = await self._counted(answer, key)
            except Exception as exc:  # the list as it came
                log.warning("album list counts failed: %s", type(exc).__name__)
                document = None
            if document is None and unchanged is not None:
                return unchanged
            # Compressed as Navidrome compresses it (a sync's pages are large).
            return answer.reply(document=document, compress=accepts_gzip(call))

        return handle

    async def _counted(self, answer: LibraryAnswer, key: str) -> dict[str, Any] | None:
        """The answer's document with the complete counts, or None when nothing changed.
        A selected library list counts the selected songs, which can match the plan's
        number while other songs are left out: there the album's original songs, as the
        list's snapshot has them, must be the plan's owned songs, all selected."""
        directory = key == "directory"
        if directory and not _lists_albums(answer.body):
            return None
        found = await answer.parsed(key)
        if found is None:
            return None
        document, container = found
        albums = [
            a
            for a in container.get("child" if directory else "album") or []
            if isinstance(a, dict) and (not directory or a.get("isDir") is True)
        ]
        shown = await self.fills.shown(str(a.get("id") or "") for a in albums)
        originals = answer.original_songs
        if originals is None and answer.originals is not None and shown:
            originals = await answer.originals(sorted(shown))
        changed = False
        for album in albums:
            ident = str(album.get("id") or "")
            plan = shown.get(ident)
            # The list counts exactly the plan's owned songs, as the view requires.
            if plan is None or _int(album.get("songCount"), -1) != plan.owned:
                continue
            if answer.selected_view and (originals is None or originals.get(ident) != plan.songs):
                continue
            album["songCount"] = plan.owned + len(plan.missing)
            album["duration"] = _int(album.get("duration"), 0) + sum(map(seconds, plan.missing))
            changed = True
        return document if changed else None

    async def _view(self, call: RestCall, ctx: RequestContext) -> HandlerResult:
        album_id = call.get("id") or ""
        cid = CatalogId.parse(album_id)
        plain = call.fmt == "jsonp" or ctx.head  # Navidrome's own answer, nothing added
        if (cid is not None and cid.kind != "al") or (cid is None and plain):
            return None  # (a native ID in JSONP or HEAD: nothing looked at)
        # The caller's credentials and library grant before anything is looked up (the
        # selected library's answer asks for them in any case: no request more).
        caller = await ctx.caller()
        if caller is None:
            return None  # Navidrome's own credential error
        if cid is not None:
            owner = await self.fills.owner(str(cid.ref))  # one query
            if owner is None:
                return None  # a catalog album (its virtual view)
            call = rewrite(call, {"id"}, {album_id: owner})
            if plain:
                # The catalog ID is the owned album's in every format, as in a directory:
                # Navidrome's own answer to that album, nothing matched or added.
                return Forward(call)
            album_id = owner
        elif not await self.fills.viewable(album_id):
            return None
        as_it_is = Forward(call) if cid is not None else None
        return await self._completed(call, caller, album_id, None, as_it_is)

    async def _completed(
        self,
        call: RestCall,
        caller: Caller,
        album_id: str,
        answer: LibraryAnswer | None,
        as_it_is: HandlerResult,
    ) -> HandlerResult:
        """The album's view with its missing tracks, when its plan fits Navidrome's answer
        (``answer``: already read for the caller, else read here when needed)."""
        decision, why = await self.fills.view(album_id, (caller.username, call.client))
        if (decision is None or decision.release is None) and not why:
            # Nothing to add or to log: the answer is not read (or as it was read).
            return answer.reply(compress=accepts_gzip(call)) if answer is not None else as_it_is
        if answer is None:
            answer = await library_answer(self.upstream, call, caller=caller)
        if answer is None:
            return as_it_is
        container, field = VIEWS[call.name]
        found = await answer.parsed(container)
        if answer.selected_view:
            if why and found is not None:
                log.info("album view: %s: %s; the owned songs only", _named(found[1]), why)
            return answer.reply(compress=accepts_gzip(call))
        if decision is None or decision.release is None or found is None:
            if why and found is not None:
                log.info("album view: %s: %s; the owned songs only", _named(found[1]), why)
            return answer.reply(compress=accepts_gzip(call))
        document, album = found
        library: Mapping[str, str] = (
            await self.library_artists.ids() if self.library_artists is not None else {}
        )
        if not complete(album, decision, library, field=field):
            return answer.reply(compress=accepts_gzip(call))
        answer.headers = [
            (key, str(album["songCount"]).encode())
            if key.lower() == b"x-total-count"
            else (key, value)
            for key, value in answer.headers
        ]
        return answer.reply(document=document, compress=accepts_gzip(call))


def _lists_albums(body: bytes) -> bool:
    """Whether a directory's answer has an album among its children (an artist's)."""
    return any(mark in body for mark in _ALBUM_CHILD)


def complete(
    album: dict[str, Any], decision: Decision, library: Mapping[str, str], *, field: str = "song"
) -> bool:
    """Add the release's missing tracks to Navidrome's album entry (in place), or to its
    directory (``field``: "child"). False when the answer does not hold the owned songs
    the plan links (then it is left as it is)."""
    release = decision.release
    assert release is not None
    songs = album.get(field)
    if not isinstance(songs, list):
        return False
    described = album if field == "song" else _directory_album(album, songs)
    # Exactly the owned songs the plan links: any other song (a placeholder of a fill
    # running at this moment, a file added since) means Navidrome's answer has moved on.
    owned_ids = {str(s.get("id")) for s in songs if isinstance(s, dict)}
    if owned_ids != set(decision.links.values()) or len(owned_ids) != len(songs):
        return False
    missing = [t for t in release.tracks if t.ref not in decision.links]
    added = each(
        missing, lambda t: owned_album_song(t, release, described, library=library), "track"
    )
    if not added:
        return False
    shown = {e["id"] for e in added}
    missing = [t for t in missing if song_id(t.ref) in shown]

    def place(entry: dict[str, Any]) -> tuple[int, int, int]:
        # By disc and track number as Navidrome orders the album once it is filled (an
        # owned song keeps its own tags, even a missing number), owned songs first on a tie.
        ident = str(entry.get("id"))
        return (_int(entry.get("discNumber"), 1), _int(entry.get("track"), 0),
                int(ident.startswith("sh.")))  # fmt: skip

    album[field] = sorted([*songs, *added], key=place)
    # Navidrome's album row can lag behind its songs (after placeholders were removed): the
    # count is the list's, the length its own unless the row disagrees with the list. (A
    # directory has a length only where Navidrome gives it one.)
    extra = sum(seconds(t.duration_ms) for t in missing)
    if field == "song" or "duration" in album:
        if _int(album.get("songCount"), -1) == len(songs):
            album["duration"] = _int(album.get("duration"), 0) + extra
        else:
            album["duration"] = sum(_int(s.get("duration"), 0) for s in songs) + extra
    album["songCount"] = len(songs) + len(added)
    return True


def _directory_album(directory: Mapping[str, Any], songs: list[Any]) -> dict[str, Any]:
    """The album of Navidrome's directory of it, as far as the added songs' entries read
    an album entry (``entries.owned_album_song``): the directory's own ID, name and cover,
    and what its songs say of their album - a placeholder copies those from an owned file
    too."""
    first: Mapping[str, Any] = next((s for s in songs if isinstance(s, dict)), {})
    album: dict[str, Any] = {
        "id": directory.get("id"),
        "name": directory.get("name") or first.get("album"),
        "year": first.get("year"),
        "genre": first.get("genre"),
        "genres": first.get("genres"),
        "artists": first.get("albumArtists"),
        "displayArtist": first.get("displayAlbumArtist"),
    }
    if isinstance(directory.get("coverArt"), str):
        album["coverArt"] = directory["coverArt"]
    return album


def _int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    return default


def _named(album: Mapping[str, Any]) -> str:
    return f"{album.get('artist') or album.get('displayArtist') or '?'} - {album.get('name')}"

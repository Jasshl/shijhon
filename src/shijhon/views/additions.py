"""Catalog additions to search results and artist pages.

``search3`` (JSON and XML): Navidrome's answer comes first, unchanged and in its
order; catalog artists, albums and songs fill what is left of each requested count, on
the first page (offset 0) of each type only. Among the additions an exact artist match
comes first, and that artist's albums before other artists' singles. Nothing is added to an
empty query (clients use it for full-library syncs), to a query shorter than the minimum
length, to JSONP or HEAD requests, or when the catalog does not answer within the budget:
then Navidrome's answer is passed on as it came.

``getArtist`` (JSON and XML) for an artist in the library: the catalog releases of the
artist of that name that the library does not have are added after Navidrome's albums.
Discographies are saved: a saved one answers at once and is refreshed in the
background when old; only an artist without one waits for the catalog. A client opening
many artist pages without saved discographies in a short time (a sync) gets the library's
pages alone.

De-duplication against the library: catalog items that are in the library (committed or
filled), the release an owned album is shown complete from (its match as it is now, also
right after Change edition), albums that are editions of a library album in the answer (the
edition rules of ``catalog/editions.py``) - unless no release completes that album (it needs
a look, or has no match: the catalog's editions show beside it) -, every catalog album of
the name and artist of a library album an administrator chose not to complete (whatever its
edition: apps never show two albums of one name), songs with an owned song's ISRC or with
its title, artist and length, the songs of the catalog albums an owned album of the answer
hides - but those of the release it is shown complete from, its own missing songs - (and in
top songs, those of the albums not completed by choice), and artists with an owned artist's
name. A search lists the caller's selected songs and albums only
(``collection/visibility.py``):
a catalog song or album in the library whose library copy that selection hides (a
placeholder not enabled) is kept, and stands for that copy as the copy would - opening
or playing it uses the library's song or album; the catalog's other versions and
editions of it stay out. The catalog's search and artist answers are cached and coalesced
(``catalog/cache.py``), so search-as-you-type does not become per-keystroke catalog
traffic. Catalog items credited to a library artist link to that artist.

Every ``search3`` is logged without its text: its length, the requested counts and
offsets, and what the catalog did. A client sending many different searches in a short
time gets the library's answers alone for a while (the search guard), and a client's
newer search ends the older one's wait for the catalog. Song-only searches (no artists
or albums asked for: a client's "Tracks" search, or a client looking up each track of an
album it opened) are kept apart from the others: an isolated one gets additions, but
their bursts - a few different ones within a fraction of a second - trip a guard of their
own at once and get the library's answers (an advanced setting turns their additions
off altogether); they have one
catalog lookup of their own at a time (their failures do not pause the others'
additions), they never end the wait of a search of the other kind, and the albums they
find are not queued for matching (they are lookups, not answers a listener sees).

``getTopSongs`` (JSON and XML) of an artist without songs in the library:
the catalog's top songs of that artist, as catalog songs
like search results, up to the requested count (the catalog's first 10). The request
names the artist; the name is the catalog artist shown most recently with exactly that
name (a search result, an artist page), else the first exact match of a catalog search.
A catalog artist ID (Navidrome 0.65.0 also takes ``id``) is that artist, or - one the
library has - the library artist's. An artist with songs in the library gets Navidrome's
answer. It is a view: top songs are saved like discographies, only an artist without
saved ones waits for the catalog (the same budget), nothing is asked while the client
walks artist pages or trips the search guard, and a catalog that fails or is too slow
leaves Navidrome's answer (its empty one).

The folder methods get the same, in their own form (Navidrome 0.65.0 answers them from
the same artists and albums, with the same IDs): ``search2`` as ``search3`` - artists as
``{id, name}``, albums as directory entries -, and ``getMusicDirectory`` of a library
artist as ``getArtist``, its catalog releases as directory entries of that directory. An
artist's directory lists the caller's selected library (``collection/visibility.py``), so
a release in the library whose album the selection hides keeps its entry there, as in a
selected search. The directory entries of Navidrome's own albums do not say what the
edition rules read of an album (its release type, a compilation, its version): those are
read from Navidrome's ID3 answer for the same albums, beside the catalog's lookup, and
an album it does not tell of counts as one of unknown type.

Credentials are checked before any catalog call.
"""

from __future__ import annotations

import logging
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Mapping
from dataclasses import replace
from typing import Any, TypeVar

import anyio

from shijhon.catalog.addon import IDENTITY_CHANGED
from shijhon.catalog.artwork import ArtworkIndex
from shijhon.catalog.base import (
    ARTISTS,
    Catalog,
    CatalogError,
    PartialReleases,
    SearchResults,
    client_artwork_template,
)
from shijhon.catalog.base import scope as catalog_scope
from shijhon.catalog.base import search as search_only
from shijhon.catalog.editions import (
    LibraryAlbum,
    dedupe_editions,
    held_by_library,
    merge_twins,
)
from shijhon.catalog.model import (
    CatalogArtist,
    CatalogRef,
    CatalogRelease,
    CatalogTrack,
    ReleaseKind,
    Twins,
)
from shijhon.collection.visibility import changed
from shijhon.locks import KeyedLocks
from shijhon.matching.normalize import (
    artist_names,
    featured_names,
    fold,
    recording_key,
    title_key,
)
from shijhon.navidrome.client import NavidromeError, NavidromeService
from shijhon.proxy.app import Forward, Handler, HandlerResult, RequestContext
from shijhon.proxy.auth import Caller
from shijhon.proxy.params import RestCall, folders_read
from shijhon.proxy.responses import subsonic_ok
from shijhon.proxy.upstream import Upstream
from shijhon.store import Store
from shijhon.views.answers import (
    KEPT_DIRECTORY,
    LibraryAnswer,
    Shown,
    accepts_gzip,
    library_answer,
    raw_library_answer,
)
from shijhon.views.bursts import Burst, Bursts, Client
from shijhon.views.covers import CoverPrefetch
from shijhon.views.discographies import Discographies
from shijhon.views.entries import (
    album_child,
    album_entry,
    artist_child,
    artist_entry,
    each,
    song_entry,
)
from shijhon.views.ids import CatalogId, artist_id
from shijhon.views.library_artists import LibraryArtists
from shijhon.views.library_songs import LibrarySongs, Unknown
from shijhon.views.library_songs import isrcs as _isrcs
from shijhon.views.library_songs import same_recording as _same_recording
from shijhon.views.library_songs import same_song as _same_song
from shijhon.views.shown import ShownArtists, discography_artist, known_names

log = logging.getLogger(__name__)
T = TypeVar("T")
Spawn = Callable[[Callable[[], Coroutine[Any, Any, None]]], None]

SEARCH_LIMIT = 25  # catalog results per type: one cached answer serves every client
MAX_COUNT = 500  # larger requested counts are syncs, not searches: no additions
MAX_PENDING = 4  # catalog lookups for additions running at a time
# After the catalog's rate limit, additions rest for its Retry-After, this long at least -
# or, when it named no time, RATE_REST.
RATE_MIN_REST = 60.0
RATE_REST = 300.0
ARTIST_BUDGET = 1.0  # seconds a search answer waits for its entries' artist items
# Song-only searches' lookups at a time, apart from the others: bursts no longer
# reach them (their settle and guard), and a typed "Tracks" query's superseded lookups
# go on for the cache while the newest one needs a slot of its own.
SONG_LOOKUPS = 4
TOP_SONGS = 10  # an artist's top songs asked of the catalog and saved (one request)
TOP_COUNT = 50  # getTopSongs' count when a client names none (Navidrome's default)
NAME_SECONDS = 600.0  # how long a library artist's name, asked by its ID, is remembered
NAMES_REMEMBERED = 5000
_TYPES = (
    ("artist", "artistCount", "artistOffset"),
    ("album", "albumCount", "albumOffset"),
    ("song", "songCount", "songOffset"),
)
_SPACES = re.compile(r"\s+")
# Artist names that stand for no one artist: their pages get no additions.
_NOBODY = {"variousartists", "various", "va", "unknownartist", "unknown", "soundtrack"}
# The folder methods (each answers as its ID3 twin does, in the folder form).
FOLDER_SEARCH = "search2"
DIRECTORY = "getMusicDirectory"
# What the edition rules read of a library album that its directory entry does not say.
_ALBUM_FACTS = ("releaseTypes", "isCompilation", "version")
# The albums asked of Navidrome's ID3 search for those facts: enough for a selected
# search's page, whose albums need not be Navidrome's first ones.
FACT_ROWS = 100
# How long those facts of an album are kept (its tags seldom change), and of how many.
FACT_SECONDS = 600.0
FACTS_KEPT = 20_000
# The longest an answer waits for them (they are optional: without them, the albums not
# known yet are of unknown type), within what is left of the request's budget.
FACT_WAIT = 1.0
# An album's ID3 entries by ID, for the albums a folder answer shows (``_album_facts``;
# None: they could not be read).
Facts = Callable[[], Awaitable[Mapping[str, Mapping[str, Any]] | None]]


class SearchReport:
    """One ``search3`` or ``search2`` for the instance log: never its text, only its length,
    the requested counts and offsets, what the catalog did, and what was added."""

    def __init__(self, call: RestCall) -> None:
        self.client = _printable(call.client) or "?"
        self.method = FOLDER_SEARCH if call.name == FOLDER_SEARCH else "search3"
        self.length = 0
        self.counts = ", ".join(
            f"{kind} {_number(call.get(count), 20)}@{_number(call.get(offset), 0)}"
            for kind, count, offset in _TYPES
        )
        self.catalog = "not asked"
        self.added: dict[str, int] = {}
        self.started = time.perf_counter()

    def skipped(self, why: str) -> HandlerResult:
        """Navidrome answers alone."""
        self.catalog = f"skipped: {why}"
        return None

    def __str__(self) -> str:
        query = f"{self.length} characters" if self.length else "empty query"
        added = "/".join(str(self.added.get(kind, 0)) for kind, _, _ in _TYPES)
        return (
            f"{self.method} c={self.client}: {query}; {self.counts}; catalog {self.catalog};"
            f" added {added} (artists/albums/songs); {time.perf_counter() - self.started:.2f}s"
        )


class TopSongsReport:
    """One ``getTopSongs`` for the instance log: never the artist's name."""

    def __init__(self, call: RestCall, *, by_id: bool) -> None:
        self.client = _printable(call.client) or "?"
        self.by_id = by_id
        self.library = "not checked"
        self.catalog = "not asked"
        self.own = 0  # Navidrome's own top songs
        self.songs = 0  # the catalog's, added
        self.native = 0  # ... of them the library's own entries
        self.started = time.perf_counter()

    def __str__(self) -> str:
        return (
            f"getTopSongs c={self.client}: an artist {'ID' if self.by_id else 'name'};"
            f" in the library: {self.library}; Navidrome's own: {self.own};"
            f" catalog {self.catalog}; {self.songs} of the catalog's songs added"
            f" ({self.native} as the library's); {time.perf_counter() - self.started:.2f}s"
        )


class CatalogAdditions:
    def __init__(
        self,
        catalog: Catalog | None,
        store: Store,
        upstream: Upstream,
        *,
        navidrome: NavidromeService | None = None,
        min_query_length: int = 3,
        budget_seconds: float = 8.0,
        artist_pages: bool = True,
        library_id: int = 1,
        spawn: Spawn | None = None,
        rest_seconds: float = 30.0,
        cache_seconds: float = 3600.0,
        library_artists: LibraryArtists | None = None,
        discographies: Discographies | None = None,
        artist_sync: Bursts | None = None,
        search_guard: Bursts | None = None,
        song_search_guard: Bursts | None = None,
        song_rate_guard: Bursts | None = None,
        twins: Twins = Twins.EXPLICIT,
        song_only_additions: bool = True,
        song_settle_seconds: float = 0.15,
        artwork: ArtworkIndex | None = None,
        top_sync: Bursts | None = None,
        shown: ShownArtists | None = None,
        server: Callable[[], dict[str, object]] = dict,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.catalog = catalog
        # Saved discographies' artwork is noted here, for their covers.
        self.artwork = artwork
        self.store = store
        self.upstream = upstream
        self.navidrome = navidrome  # service account
        self.min_query_length = max(1, min_query_length)
        self.budget = budget_seconds
        self.artist_pages = artist_pages
        self.library_id = library_id
        self.spawn = spawn  # background work for the app's lifetime
        self.rest_seconds = rest_seconds
        self.cache_seconds = cache_seconds  # how long the catalog's cache keeps an answer
        self.library_artists = library_artists
        self.discographies = discographies
        self.artist_sync = artist_sync
        # Top songs of artists not in the library, many in a short time: a client walking
        # artist pages (their own count, with the artist pages' settings).
        self.top_sync = top_sync
        # The catalog artists clients were shown, by name (getTopSongs names artists).
        self.shown = shown
        # Which of the catalog's songs the library has (top songs).
        self.library_songs = LibrarySongs(store, navidrome, upstream, clock=clock)
        self.server = server  # Navidrome's envelope fields
        self.search_guard = search_guard
        self.song_search_guard = song_search_guard  # song-only searches' bursts
        # Song-only searches sent one at a time, many in a while: the search guard's
        # settings, apart from the other searches.
        self.song_rate_guard = song_rate_guard
        # Each client's song-only term a newer one extends or shortens (typing): one term.
        self._song_terms: dict[Client, str] = {}
        self.twins = twins  # clean/explicit twins: which to show
        # Song-only searches get additions when isolated; off: never. They
        # wait a moment first: the next search of a burst supersedes them meanwhile.
        self.song_only_additions = song_only_additions
        self.song_settle = song_settle_seconds
        # Owned albums a search result or an artist page shows: matched and filled in the
        # background, when set.
        self.exposed: Callable[[Client, Iterable[str]], None] | None = None
        # Of the owned albums an answer shows, those no release completes (in review,
        # without a match): the catalog's editions show beside them.
        self.unsettled: Callable[[Iterable[str]], Awaitable[set[str]]] | None = None
        # ... and those an administrator chose not to complete: no catalog album of their
        # name is shown beside them, whatever its edition (``excluding``).
        self.excluded: Callable[[Iterable[str]], Awaitable[set[str]]] | None = None
        # The owned albums shown complete among these album IDs, or completed from one of
        # these releases, with the release each is completed from now: its card is hidden
        # as a written release's is.
        self.completing: (
            Callable[[Iterable[str], Iterable[str]], Awaitable[dict[str, str]]] | None
        ) = None
        # The name and artist of every album an administrator chose not to complete (top
        # songs, which have no album entries to ask by).
        self.not_completed: Callable[[], Awaitable[list[tuple[str, str]]]] | None = None
        self.clock = clock
        # After the catalog failed (unavailable, rate limited), additions pause until then;
        # ... and, after its rate limit, until when it limits requests (for the log).
        self.resting_until = 0.0
        self.limited_until = 0.0
        # Catalog lookups for additions still running, by what they look up; the ones
        # started by song-only searches.
        self._running: dict[str, tuple[anyio.Event, list[Any]]] = {}
        self._song_lookups: set[str] = set()
        # When each lookup last succeeded: the catalog's cache answers it for a while.
        self._answered: dict[str, float] = {}
        # Library artists' names by their IDs, asked of Navidrome for top songs (guests on a
        # song: not in the index of album artists): one lookup at a time for an ID.
        self._naming = KeyedLocks()
        self._names: dict[str, tuple[str, float]] = {}
        # Each client's latest search of each kind (song-only or not): its term, and an
        # event that ends its wait.
        self._latest: dict[tuple[Client, bool], tuple[str, anyio.Event]] = {}
        # What the edition rules read of library albums that folder answers showed, by
        # album ID, each until a time (``_described``).
        self._facts: dict[str, tuple[dict[str, Any], float]] = {}
        self.catalog_searches = 0  # observable in tests: searches that reached the catalog
        # The covers of the first catalog items of an answer, fetched ahead.
        self.prefetch: CoverPrefetch | None = None

    def handlers(
        self,
        get_artist: Handler | None = None,
        ids: Handler | None = None,
        get_directory: Handler | None = None,
    ) -> dict[str, Handler]:
        """``search3`` and ``search2``, and ``getArtist``: library artists get the
        additions; a catalog artist opens as the library artist of that name if there is
        one, else as ``get_artist`` (the virtual view). ``getMusicDirectory`` the same,
        for an artist's directory (``get_directory``: the virtual view). ``getTopSongs``;
        a request it leaves alone goes to ``ids`` (catalog IDs in any method)."""
        top_songs = _unbroken(self.top_songs)

        async def top(call: RestCall, ctx: RequestContext) -> HandlerResult:
            found = await top_songs(call, ctx)
            if found is None and ids is not None:
                return await ids(call, ctx)
            return found

        views: dict[str, Handler] = {
            "search3": _unbroken(self.search3),
            FOLDER_SEARCH: _unbroken(self.search3),
            "getTopSongs": top,
        }
        if self.artist_pages:
            library_page = _unbroken(self.artist_page)

            def page(virtual: Handler | None) -> Handler:
                async def artist(call: RestCall, ctx: RequestContext) -> HandlerResult:
                    if CatalogId.parse(call.get("id")) is None:
                        return await library_page(call, ctx)
                    try:
                        found = await self.catalog_artist_page(call, ctx)
                    except Exception as exc:
                        log.warning("catalog artist page failed: %s", type(exc).__name__)
                        found = None
                    if found is not None:
                        return found
                    return await virtual(call, ctx) if virtual is not None else None

                return artist

            views["getArtist"] = page(get_artist)
            views[DIRECTORY] = page(get_directory)
        return views

    # --- search3 ---------------------------------------------------------------------------

    async def search3(self, call: RestCall, ctx: RequestContext) -> HandlerResult:
        """``search3``, and ``search2`` in its form."""
        catalog = self.catalog
        if catalog is None:
            return None
        report = SearchReport(call)
        try:
            return await self._search3(call, ctx, catalog, report)
        finally:
            log.info("%s", report)

    async def _search3(
        self, call: RestCall, ctx: RequestContext, catalog: Catalog, report: SearchReport
    ) -> HandlerResult:
        term = _term(call.get("query"))
        report.length = len(term)
        if call.fmt == "jsonp" or call.http_method == "HEAD":
            return report.skipped("JSONP" if call.fmt == "jsonp" else "HEAD")
        if not term:
            return report.skipped("empty query")  # clients' full-library syncs
        if len(term) < self.min_query_length:
            return report.skipped("short query")
        wanted = _wanted(call)
        if not wanted:
            return report.skipped("sync-sized or later pages")
        songs_only = set(wanted) == {"song"}
        if songs_only and not self.song_only_additions:
            return report.skipped("song-only search")  # off: the library answers
        if not self._this_library(call):
            return report.skipped("another music folder")
        # Before Navidrome is asked for the library's answer: credentials it refuses reach
        # it once, not twice (its login limit counts each failure).
        caller = await ctx.caller()
        if caller is None:
            return report.skipped("credentials")  # Navidrome's refusal, or its own answer
        client = (caller.username, call.client)
        folders = call.name == FOLDER_SEARCH
        container = "searchResult2" if folders else "searchResult3"
        results: list[SearchResults] = []
        answers: list[LibraryAnswer | None] = []

        async def library(stop: anyio.CancelScope) -> None:
            answer = await self._navidrome(call, caller=caller)
            answers.append(answer)
            found = await answer.parsed(container) if answer is not None else None
            if found is None or not _room(found[1], wanted):
                if report.catalog == "not asked":
                    report.catalog = "not needed"
                stop.cancel()  # nothing can be added: no need to wait for the catalog

        async def search() -> None:
            if self._guarded(client, term, songs_only):
                report.catalog = "skipped: " + _guard_name(songs_only)
                return
            same = self._latest.get((client, songs_only), ("", None))[0] == term
            newer = self._newest(client, term, songs_only)
            if songs_only and self.song_settle > 0 and not same:
                with anyio.move_on_after(self.song_settle):
                    await newer.wait()
                if newer.is_set():
                    report.catalog = "superseded"  # the next search of a burst came
                    return
                guards = (self.song_search_guard, self.song_rate_guard)
                if any(g is not None and g.bursting(client) for g in guards):  # tripped
                    report.catalog = "skipped: " + _guard_name(songs_only)
                    return
            self.catalog_searches += 1
            found, report.catalog = await self._within_budget(
                f"search:{term}",
                lambda: catalog.search(term, SEARCH_LIMIT),
                stop=newer,
                songs_only=songs_only,
            )
            if found is not None:
                results.append(found)

        async with anyio.create_task_group() as tg:
            tg.start_soon(library, tg.cancel_scope)
            tg.start_soon(search)
        answer = answers[0] if answers else None
        if answer is None:
            return None
        compress = accepts_gzip(call)  # as Navidrome compresses its answers
        found = await answer.parsed(container)
        if found is not None and not songs_only:  # a track lookup shows the listener nothing
            await self._expose_search(call, ctx, found[1])
        if found is None or not results:
            return answer.reply(compress=compress)
        document, library_results = found
        try:
            facts: Facts | None = None
            if folders:
                rows = min(MAX_COUNT, max(FACT_ROWS, wanted.get("album", 0) * 3))
                counts = {"albumCount": str(rows), "albumOffset": "0",
                          "artistCount": "0", "songCount": "0"}  # fmt: skip
                facts = lambda: self._album_facts(call, "search3", counts)  # noqa: E731
            left = self.budget - (time.perf_counter() - report.started)
            additions = await self._search_additions(
                term, wanted, library_results, results[0], answer.shown, facts, max(0.0, left)
            )
        except Exception as exc:  # Navidrome's answer, rather than asking it again
            log.warning("search additions failed: %s", type(exc).__name__)
            return answer.reply(compress=compress)
        report.added = {kind: len(entries) for kind, entries in additions.items()}
        if not any(additions.values()):
            return answer.reply(compress=compress)
        for kind, entries in additions.items():
            if entries:
                library_results[kind] = [*library_results.get(kind, []), *entries]
        if self.prefetch is not None and not songs_only:
            shown = [e for kind in ("artist", "album", "song") for e in additions.get(kind, [])]
            self.prefetch.page(client, shown)
        if self.shown is not None and additions.get("artist"):  # by name, for getTopSongs
            added = {e["id"] for e in additions["artist"]}
            self.shown.shown(a for a in results[0].artists if artist_id(a.ref) in added)
        return answer.reply(document=document, compress=compress)

    def _guarded(self, client: Client, term: str, songs_only: bool) -> bool:
        """The search guard: a client sending many different searches in a short time gets
        the library's answers alone for a while. Song-only searches have guards of their
        own, so a client's burst of them leaves its other searches alone: one for
        bursts, where a term extending or shortening the previous one is the same
        search (typing), and one with the search guard's settings for song-only searches
        sent one at a time. When one trips, the client's song-only search waiting for the
        catalog is answered from the library too."""
        if not songs_only:
            return self._note(self.search_guard, client, term, songs_only)
        what = self._song_term(client, term)
        tripped = [self._note(g, client, what, True) for g in (self.song_search_guard,
                                                               self.song_rate_guard)]  # fmt: skip
        if any(tripped):
            waiting = self._latest.get((client, True))
            if waiting is not None:
                waiting[1].set()
        return any(tripped)

    def _song_term(self, client: Client, term: str) -> str:
        """The song-only search a term belongs to: the client's previous one when it only
        extends or shortens it (typing), else itself."""
        previous = self._song_terms.get(client)
        if previous is not None and (term.startswith(previous) or previous.startswith(term)):
            return previous
        if len(self._song_terms) > 1024:
            self._song_terms.clear()
        self._song_terms[client] = term
        return term

    def _note(self, guard: Bursts | None, client: Client, what: str, songs_only: bool) -> bool:
        if guard is None:
            return False
        burst = guard.note(client, what)
        if burst is Burst.STARTED:
            log.info(
                "%s: %s sent %d different %s within %gs;"
                " answering those from the library alone for at least %gs",
                _guard_name(songs_only),
                _printable(client[1]) or "a client",
                guard.count(client),
                "song-only searches" if songs_only else "searches",
                guard.window,
                max(guard.pause, guard.window),
            )
        return burst is not Burst.NO

    def _newest(self, client: Client, term: str, songs_only: bool) -> anyio.Event:
        """This search is the client's newest of its kind: an older one with another term
        stops waiting for the catalog (its lookup goes on for the cache). The event is set
        when a newer search arrives. Song-only searches and the others are kept apart: a
        client's track lookups never end the wait of a search the listener typed."""
        key = (client, songs_only)
        previous = self._latest.get(key)
        if previous is not None and previous[0] == term:
            return previous[1]
        if previous is not None:
            previous[1].set()
        if len(self._latest) > 1024:
            self._latest.clear()
        newest = anyio.Event()
        self._latest[key] = (term, newest)
        return newest

    async def _search_additions(
        self,
        term: str,
        wanted: dict[str, int],
        library: dict[str, Any],
        found: SearchResults,
        shown: Shown | None = None,
        facts: Facts | None = None,
        fact_wait: float = FACT_WAIT,
    ) -> dict[str, list[dict[str, Any]]]:
        """``shown``: what the caller's selection shows, when ``library`` is a selected
        search (``LibraryAnswer.shown``). ``facts``: the search is ``search2`` - its
        additions in the folder form, and what the edition rules read of its library
        albums asked for (once, and only when a catalog album or song could be hidden by
        one)."""
        folders = facts is not None
        query = fold(term)
        library_artists = await self._library_entries()
        artists_index = {name: str(entry["id"]) for name, entry in library_artists.items()}
        additions: dict[str, list[dict[str, Any]]] = {}
        shown_albums: list[CatalogRelease] = []
        shown_songs: list[CatalogTrack] = []
        owned_artists = _entries(library, "artist")
        owned_albums = _entries(library, "album")
        owned_songs = _entries(library, "song")
        if (room := wanted.get("artist", 0) - len(owned_artists)) > 0:
            names = {fold(a.get("name")) for a in owned_artists}
            artists = _unique(a for a in found.artists if fold(a.name) not in names)
            artists.sort(key=lambda a: fold(a.name) != query)
            # Select library entries and cut first: only shown catalog artists need DNS.
            ids = {a.get("id") for a in owned_artists}
            kept = []
            pictures: list[tuple[dict[str, Any], CatalogArtist]] = []
            for artist in artists:
                native = library_artists.get(fold(artist.name))
                entries = each(
                    (artist,),
                    lambda a: (
                        library_artists.get(fold(a.name))
                        or artist_entry(replace(a, artwork_template=None))
                    ),
                    "artist",
                )
                if not entries or entries[0]["id"] in ids:
                    continue
                entry = entries[0]
                ids.add(entry["id"])
                kept.append(entry)
                if native is None:
                    pictures.append((entry, artist))
                if len(kept) >= room:
                    break
            if self.catalog is not None:

                async def checked(entry: dict[str, Any], artist: CatalogArtist) -> None:
                    assert self.catalog is not None
                    template = await client_artwork_template(self.catalog, artist.artwork_template)
                    entry.update(artist_entry(replace(artist, artwork_template=template)))

                async with anyio.create_task_group() as tasks:
                    for entry, artist in pictures:
                        tasks.start_soon(checked, entry, artist)
            additions["artist"] = kept
        album_room = wanted.get("album", 0) - len(owned_albums)
        song_room = wanted.get("song", 0) - len(owned_songs)
        listed = {a.get("id") for a in owned_albums}
        if (
            facts is not None
            and owned_albums
            and ((album_room > 0 and found.albums) or (song_room > 0 and found.songs))
        ):
            owned_albums = await self._described(owned_albums, facts, whole=False, wait=fact_wait)
        of_songs = [s for s in owned_songs if s.get("albumId") not in listed]
        # The albums the answer shows: its albums, then those of its songs, unless listed
        # (and typed) among the albums.
        showing = [(a.get("id"), library_album(a)) for a in owned_albums]
        showing += [(s.get("albumId"), album_of_song(s)) for s in of_songs]
        left: set[str] = set()
        if album_room > 0 or (song_room > 0 and found.songs):
            left = await self._excluded(ident for ident, _ in showing)
        if (room := album_room) > 0:
            open_ = await self._unsettled(ident for ident, _ in showing)
            known = [album for ident, album in showing if ident not in open_]
            excluded = [album for ident, album in showing if ident in left]
            albums = await self._missing_releases(found.albums, known, shown, excluded=excluded)
            albums.sort(key=lambda r: _album_rank(r, query))
            shown_albums = albums[:room]
        if (room := song_room) > 0:
            hidden = await self._hidden_albums(found, showing, left) if found.songs else set()
            songs = await self._missing_songs(found.songs, owned_songs, shown, hidden_albums=hidden)
            songs.sort(key=lambda t: query not in artist_names(t.artist))
            shown_songs = songs[:room]
        shown_albums, shown_songs = await self._with_artist_refs(
            found.artists, shown_albums, shown_songs
        )
        if folders and "artist" in additions:
            additions["artist"] = [artist_child(entry) for entry in additions["artist"]]
        credited = known_names(self.shown, found.artists)
        if "album" in wanted:
            build = album_child if folders else album_entry
            additions["album"] = each(
                shown_albums, lambda r: build(r, library=artists_index, names=credited), "album"
            )
        if "song" in wanted:
            additions["song"] = each(
                shown_songs, lambda t: song_entry(t, library=artists_index, names=credited), "song"
            )
        return {kind: entries for kind, entries in additions.items() if kind in wanted}

    async def _with_artist_refs(
        self,
        artists: tuple[CatalogArtist, ...],
        albums: list[CatalogRelease],
        songs: list[CatalogTrack],
    ) -> tuple[list[CatalogRelease], list[CatalogTrack]]:
        """Search results name no artist items: those of the entries shown are taken from the
        search's own artists by name (every name of the credit, split on "feat."), else
        asked for (within a short budget; without them, entries reference their artists
        through the song or album)."""
        by_name = {fold(a.name): a.ref for a in artists}

        def named(credit: str) -> tuple[CatalogRef, ...]:
            refs = [by_name.get(fold(p)) for p in featured_names(credit) or [credit]]
            return tuple(r for r in refs if r is not None) if all(refs) else ()

        albums = [a if a.artist_refs else replace(a, artist_refs=named(a.artist)) for a in albums]
        songs = [t if t.artist_refs else replace(t, artist_refs=named(t.artist)) for t in songs]
        missing_songs = tuple(t.ref.id for t in songs if not t.artist_refs)
        missing_albums = tuple(a.ref.id for a in albums if not a.artist_refs)
        if (not missing_songs and not missing_albums) or self.catalog is None:
            return albums, songs
        found: dict[str, tuple[CatalogRef, ...]] = {}
        try:
            with anyio.move_on_after(ARTIST_BUDGET):
                found = await self.catalog.artists_of(missing_songs, missing_albums)
        except CatalogError as exc:
            log.info("artists of search results unavailable: %s", exc.reason)
        albums = [replace(a, artist_refs=found.get(f"albums:{a.ref.id}", a.artist_refs))
                  for a in albums]  # fmt: skip
        songs = [replace(t, artist_refs=found.get(f"songs:{t.ref.id}", t.artist_refs))
                 for t in songs]  # fmt: skip
        return albums, songs

    def _expose(self, client: Client, albums: list[dict[str, Any]]) -> None:
        """Owned albums a search result or an artist page shows."""
        if self.exposed is not None:
            self.exposed(client, [str(a.get("id")) for a in albums if a.get("id")])

    async def _expose_search(
        self, call: RestCall, ctx: RequestContext, found: dict[str, Any]
    ) -> None:
        """The albums of a search's library results - albums, then the songs' albums -
        for a verified caller the search guard is not holding back."""
        if self.exposed is None:
            return
        caller = await ctx.caller()
        if caller is None:
            return
        client = (caller.username, call.client)
        if self.search_guard is not None and self.search_guard.bursting(client):
            return
        albums = _entries(found, "album")
        albums += [{"id": s.get("albumId")} for s in _entries(found, "song")]
        unique = {str(a["id"]): a for a in albums if a.get("id")}
        self._expose(client, list(unique.values()))

    async def _library(self) -> Mapping[str, str]:
        """The library's artists by folded name (none when unavailable)."""
        return {name: str(entry["id"]) for name, entry in (await self._library_entries()).items()}

    async def _library_entries(self) -> dict[str, dict[str, Any]]:
        if self.library_artists is None:
            return {}
        try:
            return await self.library_artists.entries()
        except Exception as exc:
            log.info("library artists unavailable: %s", type(exc).__name__)
            return {}

    async def _library_artist(self, name: str) -> str | None:
        """The library artist with exactly this (folded) name: from the index, else asked
        live (an artist added since the index was fetched)."""
        return (await self._library_artist_checked(name))[0]

    async def _library_artist_checked(self, name: str) -> tuple[str | None, bool]:
        """(The library artist with exactly this (folded) name, whether that is known): from
        the index of album artists, else asked live - Navidrome's search finds every artist
        with songs in the library, guests on a song too. Not known: Navidrome not asked."""
        wanted = fold(name)
        if not wanted:
            return None, True
        if found := (await self._library()).get(wanted):
            return found, True
        if self.navidrome is None:
            return None, False
        try:
            answer = await self.navidrome.subsonic(
                "search3",
                [
                    ("query", name),
                    ("artistCount", "100"),
                    ("albumCount", "0"),
                    ("songCount", "0"),
                    ("musicFolderId", str(self.library_id)),
                ],
            )
        except NavidromeError as exc:
            log.info("library artist lookup failed: %s", exc)
            return None, False
        artists = answer.get("searchResult3", {}).get("artist", [])
        found = next((str(a["id"]) for a in artists if fold(a.get("name")) == wanted), None)
        return found, True

    # --- artist pages ------------------------------------------------------------------------

    async def artist_page(self, call: RestCall, ctx: RequestContext) -> HandlerResult:
        """A library artist's page (``getArtist``) or directory (``getMusicDirectory``),
        with the catalog releases of the artist of that name that the library lacks. Any
        other directory (an album's) is Navidrome's answer as it came."""
        catalog = self.catalog
        if catalog is None or call.fmt == "jsonp" or call.http_method == "HEAD":
            return None
        if not call.get("id"):
            return None
        caller = await ctx.caller()
        if caller is None:
            return None
        # (A directory's answer may have been read for this caller already: its kind.)
        kept = ctx.kept.get(KEPT_DIRECTORY) if call.name == DIRECTORY else None
        answer = kept if isinstance(kept, LibraryAnswer) else None
        if answer is None:
            answer = await self._navidrome(call, caller=caller)
        if answer is None:
            return None

        def releases(owned: list[dict[str, Any]], name: str, page: Page) -> Awaitable[Any]:
            return self._discography(catalog, name, owned, page)

        return await self._with_releases(
            call, answer, releases, "name:{}", (caller.username, call.client), accepts_gzip(call)
        )

    async def catalog_artist_page(self, call: RestCall, ctx: RequestContext) -> HandlerResult:
        """A catalog artist the library has (an artist of the same name): the library
        artist's page with this artist's missing releases, so no album shows twice. None:
        the virtual view answers."""
        catalog, text = self.catalog, call.get("id") or ""
        cid = CatalogId.parse(text)
        if cid is None or cid.kind != "ar" or catalog is None or self.navidrome is None:
            return None
        if cid.ref.catalog != catalog.key or call.fmt == "jsonp" or call.http_method == "HEAD":
            return None
        caller = await ctx.caller()
        if caller is None:
            return None  # the virtual view forwards: Navidrome's credential error
        deadline = self.clock() + self.budget  # one wait for the whole page
        artist, _ = await self._within_budget(f"artist:{cid}", lambda: catalog.artist(cid.ref.id))
        native = await self._library_artist(artist.name) if artist is not None else None
        if native is None:
            return None
        asked = call.rewritten(lambda k, v: native if k == "id" and v == text else None)
        answer = await self._navidrome(asked, caller=caller)
        if answer is None or await answer.parsed(_page(call)[0]) is None:
            return None

        def releases(owned: list[dict[str, Any]], name: str, page: Page) -> Awaitable[Any]:
            return catalog.artist_releases(cid.ref.id)

        return await self._with_releases(
            asked,
            answer,
            releases,
            f"artist:{cid.ref}",
            (caller.username, call.client),
            accepts_gzip(call),
            budget=max(0.0, deadline - self.clock()),  # what the artist's lookup left
        )

    async def _with_releases(
        self,
        call: RestCall,
        answer: LibraryAnswer,
        releases: Callable[[list[dict[str, Any]], str, Page], Awaitable[Any]],
        key: str,
        client: Client,
        compress: bool,
        *,
        budget: float | None = None,
    ) -> HandlerResult:
        """``call``: the request ``answer`` is Navidrome's answer to. ``budget``: what is
        left of the request's one wait for the catalog (None: all of it)."""
        container, field = _page(call)
        folders = call.name == DIRECTORY
        found = await answer.parsed(container)
        if found is None or (folders and not _artist_directory(found[1])):
            return answer.reply(compress=compress)
        document, artist = found
        owned = _entries(artist, field)
        name = str(artist.get("name") or "")
        if fold(name) not in _NOBODY:
            self._expose(client, owned)
        catalog = self.catalog
        if not fold(name) or catalog is None:
            return answer.reply(compress=compress)
        # Saved per catalog and region: another one has other releases and IDs.
        scope = catalog_scope(catalog)
        described = owned
        discography: tuple[CatalogRelease, ...] | None = None
        # The artist's whole page, as Shijhon's service account reads it - the same for
        # every account: read at most once for this request, and only within what is left
        # of its budget, for both what the edition rules read of the folder's albums and
        # which same-name catalog artist it is.
        deadline = self.clock() + (self.budget if budget is None else budget)
        page = _Once(
            lambda: self._service_page(str(artist.get("id") or "")),
            lambda: max(0.0, deadline - self.clock()),
        )

        async def lookup() -> None:
            nonlocal discography
            discography = await self._discography_for(
                f"{scope}:{key.format(fold(name))}",
                lambda: releases(owned, name, page.albums),
                client,
                budget,
            )

        async def describe() -> None:
            nonlocal described
            # (The artist's page lists all of the artist's albums: one missing there has
            # no facts to know.)
            described = await self._described(
                owned, page.get, whole=True, wait=max(0.0, deadline - self.clock())
            )

        if folders and owned and not self._facts_known(owned):
            # A directory's albums as the edition rules read them: asked beside the catalog.
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(lookup)
                tasks.start_soon(describe)
        else:
            await lookup()
            if folders and owned:
                await describe()  # (kept from an earlier answer: nothing asked)
        if not isinstance(discography, PartialReleases):
            # (A list decided without its evidence, or not read whole: not everyone's.)
            self._stands_for(name, discography)
        try:
            known, excluded = await self._library_albums(described)
            # (A directory lists the selected library: ``shown``, as a selected search.)
            additions = await self._missing_releases(
                discography or (), known, answer.shown, excluded=excluded
            )
        except Exception as exc:  # Navidrome's answer, rather than asking it again
            log.warning("artist page additions failed: %s", type(exc).__name__)
            return answer.reply(compress=compress)
        if not additions:
            return answer.reply(compress=compress)
        library = await self._library()
        own = discography_artist(name, discography or ())
        names = known_names(self.shown, [own] if own is not None else [])
        if folders:
            parent = str(artist.get("id") or "")
            added = each(
                additions,
                lambda r: album_child(r, library=library, parent=parent, names=names),
                "album",
            )
        else:
            added = each(additions, lambda r: album_entry(r, library=library, names=names), "album")
        artist[field] = [*owned, *added]
        syncing = self.artist_sync is not None and self.artist_sync.bursting(client)
        if self.prefetch is not None and not syncing:  # a sync looks at no page
            self.prefetch.page(client, added)
        return answer.reply(document=document, compress=compress)

    def _stands_for(self, name: str, releases: Iterable[CatalogRelease] | None) -> None:
        """The catalog artist a library artist's page showed releases of is the one its
        name stands for (getTopSongs names artists): the one most of them are credited to."""
        if self.shown is None or not releases:
            return
        wanted = fold(name)
        credited = Counter(
            r.artist_refs[0]
            for r in releases
            if len(r.artist_refs) == 1 and fold(r.artist) == wanted
        )
        if credited:
            self.shown.shown([CatalogArtist(credited.most_common(1)[0][0], name)])

    async def _discography_for(
        self,
        key: str,
        fetch: Callable[[], Awaitable[Iterable[CatalogRelease]]],
        client: Client,
        budget: float | None = None,
    ) -> tuple[CatalogRelease, ...] | None:
        """A saved discography at once (refreshed in the background when old); without
        one, the catalog's within the budget. A client opening many pages that would ask
        the catalog (no saved discography, or an old one) is syncing: those pages get
        the saved discography without a refresh, or none."""
        saved = await self.discographies.get(key) if self.discographies is not None else None
        if saved is not None and self.artwork is not None:
            self.artwork.releases(saved.releases)  # their covers need no album request
        found, _ = await self._saved_for(
            key,
            lambda: _as_tuple(fetch()),
            (saved.releases, saved.fresh) if saved is not None else None,
            self.discographies.save if self.discographies is not None else None,
            self._syncing(client, key, self.artist_sync, "artist pages", "discography"),
            "discography",
            budget,
        )
        return found

    async def _saved_for[T](
        self,
        key: str,
        fetch: Callable[[], Awaitable[tuple[T, ...]]],
        saved: tuple[tuple[T, ...], bool] | None,
        save: Callable[[str, tuple[T, ...]], Awaitable[None]] | None,
        syncing: Callable[[], bool],
        what: str,
        budget: float | None = None,
    ) -> tuple[tuple[T, ...] | None, str]:
        """(A saved list at once (refreshed in the background when old); without one, the
        catalog's within the budget; while ``syncing`` (asked only when the catalog
        would be), the saved list as it is, or none - and what happened, for the log)."""
        guard = getattr(self.catalog, "validate_identity", None)
        if guard is not None:
            started = self.clock()
            allowance = self.budget if budget is None else min(budget, self.budget)
            try:
                with anyio.move_on_after(allowance) as checking:
                    await guard()
                if checking.cancel_called:
                    return (
                        (saved[0], "saved (identity unchecked)") if saved else (None, "timed out")
                    )
            except CatalogError as exc:
                # An unreadable declaration is not evidence that a saved list is foreign.
                if exc.reason == IDENTITY_CHANGED:
                    return None, "failed"
                return (saved[0], "saved (identity unchecked)") if saved else (None, "failed")
            budget = max(0.0, allowance - (self.clock() - started))

        async def fetched() -> tuple[T, ...]:
            found = await fetch()
            if save is not None and not isinstance(found, PartialReleases):
                try:
                    await save(key, found)
                except Exception as exc:  # the answer is still good for this page
                    log.warning("%s not saved: %s", what, type(exc).__name__)
            return found

        items, fresh = saved if saved is not None else (None, False)
        if fresh:
            return items, "saved"
        if syncing():
            return items, "skipped: sync" + (" (the saved list)" if items is not None else "")
        if items is not None:
            _, outcome = await self._within_budget(key, fetched, wait=False)
            return items, f"saved ({outcome})"
        return await self._within_budget(key, fetched, budget=budget)

    def _syncing(
        self, client: Client, key: str, sync: Bursts | None, pages: str, saved: str
    ) -> Callable[[], bool]:
        """Whether the client is walking many pages that would ask the catalog (this one
        counted when asked)."""

        def syncing() -> bool:
            if sync is None:
                return False
            burst = sync.note(client, key)
            if burst is Burst.STARTED:
                log.info(
                    "%s: %s opened %d pages without a fresh saved %s within %gs (a sync?);"
                    " answering those without asking the catalog",
                    pages,
                    client[1] or "a client",
                    sync.count(client),
                    saved,
                    sync.window,
                )
            return burst is not Burst.NO

        return syncing

    # --- top songs ----------------------------------------------------------------------------

    async def top_songs(self, call: RestCall, ctx: RequestContext) -> HandlerResult:
        """``getTopSongs``: the catalog's top songs of the artist, as an artist's page
        shows them - also for an artist the library has songs of: after Navidrome's
        own top songs, when it has any (as it gives them), the catalog's that those do
        not hold, in the catalog's order, up to the count. A song the library has (an
        owned one, a placeholder) is the library's own entry for the client; the others
        are catalog songs. Navidrome's answer alone whenever the catalog has no list in
        time, or the library's songs cannot be told. The artist is named, or given by an
        ID (Navidrome 0.65.0 takes one): a catalog artist's, or a library artist's own.
        None (before any work): the catalog IDs in the request are mapped as in any
        method."""
        catalog = self.catalog
        if catalog is None or call.fmt == "jsonp" or call.http_method == "HEAD":
            return None
        name = _SPACES.sub(" ", (call.get("artist") or "").strip())
        ident = call.get("id") or ""
        cid = CatalogId.parse(ident)
        if cid is not None and (cid.kind != "ar" or cid.ref.catalog != catalog.key):
            return None  # a catalog ID, but no artist's of this catalog: mapped as any
        if not ident and (not fold(name) or fold(name) in _NOBODY):
            return None
        count = _count(call.get("count"), TOP_COUNT)
        if count <= 0:
            return None
        caller = await ctx.caller()
        if caller is None:
            return None  # Navidrome answers with its own credential error
        deadline = self.clock() + self.budget  # one budget for the whole request, from here
        library_id = ident if ident and cid is None else None
        if library_id is not None:  # a library artist's own ID: the artist of that name
            name = ""
            with anyio.move_on_after(self.budget):  # (not found in time: Navidrome's answer)
                name = await self._library_name(library_id) or ""
            if not fold(name) or fold(name) in _NOBODY:
                return None  # not an artist Navidrome names: its own answer
        report = TopSongsReport(call, by_id=bool(ident))
        try:
            client = (caller.username, call.client)
            return await self._top_songs(
                call, catalog, cid, name, count, client, report, caller, library_id, deadline
            )
        finally:
            log.info("%s", report)

    async def _library_name(self, artist_id: str) -> str | None:
        """The name of the library artist with this ID: from the index of album artists,
        else asked of Navidrome (a guest on a song) - once for requests at the same time,
        and remembered a while."""
        for entry in (await self._library_entries()).values():
            if str(entry.get("id")) == artist_id:
                return str(entry.get("name") or "") or None
        if self.navidrome is None:
            return None
        async with self._naming.hold(artist_id):
            known = self._names.get(artist_id)
            if known is not None and known[1] > self.clock():
                return known[0]  # (another request asked meanwhile)
            try:
                answer = await self.navidrome.subsonic("getArtist", [("id", artist_id)])
            except NavidromeError:
                return None
            name = str((answer.get("artist") or {}).get("name") or "") or None
            if name is not None:
                if len(self._names) >= NAMES_REMEMBERED:
                    self._names.clear()
                self._names[artist_id] = (name, self.clock() + NAME_SECONDS)
            return name

    async def _top_songs(
        self,
        call: RestCall,
        catalog: Catalog,
        cid: CatalogId | None,
        name: str,
        count: int,
        client: Client,
        report: TopSongsReport,
        caller: Caller,
        library_id: str | None = None,
        deadline: float | None = None,
    ) -> HandlerResult:
        """None: what Navidrome answers, the request's catalog IDs mapped as in any
        method. ``library_id``: the library artist the request gave by its own ID.
        ``deadline``: when the request's one budget ends (begun before that artist's name
        was looked up)."""
        if deadline is None:
            deadline = self.clock() + self.budget  # one budget for the whole request

        def left() -> float:
            return max(0.0, deadline - self.clock())

        scope = catalog_scope(catalog)
        store = self.discographies
        burst = f"top:{cid.ref if cid is not None else fold(name)}"
        sync = self._syncing(client, burst, self.top_sync, "top songs", "top song list")
        artist: CatalogRef | None
        if cid is not None:  # the artist's name, to tell whether the library has it
            artist = cid.ref
            known = self.shown.name_of(artist) if self.shown is not None else None
            if known is None and store is not None:  # saved with a list before (a restart)
                known = await store.get_name(f"{scope}:top:who:{artist}")
            if known is None:
                if self._quiet(client) or sync():
                    report.catalog = "skipped: sync or burst"
                    return None  # the ID mapped as in any method
                ref = cid.ref
                looked_up, report.catalog = await self._within_budget(
                    f"artist:{cid}", lambda: catalog.artist(ref.id), budget=left()
                )
                if looked_up is None:  # (the lookup the mapping would need failed too)
                    return Forward(call)
                known = looked_up.name
            if fold(known) in _NOBODY:
                return None
            name = known
        else:
            artist = self.shown.find(name) if self.shown is not None else None
        native, sure = library_id, library_id is not None
        if library_id is None:
            with anyio.move_on_after(left()):  # the library's own answer: quick, but bounded
                native, sure = await self._library_artist_checked(name)
        report.library = "no" if sure and native is None else "yes" if sure else "unknown"
        if not sure:
            return None  # Navidrome's own answer (a catalog ID mapped as in any method)
        # What Navidrome itself answers, for an artist the library has: its top songs stay,
        # as it gives them - the catalog's follow.
        asked = call
        if cid is not None and native is not None:
            asked = call.rewritten(lambda k, v: native if k == "id" else None)
        own: LibraryAnswer | None = None
        document: dict[str, Any] | None = None
        listed: dict[str, Any] = {}
        mine: list[dict[str, Any]] = []
        if native is not None:
            with anyio.move_on_after(left()):
                own = await self._navidrome(asked, caller=caller)
            if own is None:  # unreachable, or not within the budget: the forward is its answer
                return Forward(asked)
            found = await own.parsed("topSongs")
            if found is None:
                return own.reply(compress=accepts_gzip(call))  # an error: as it gave it
            document, listed = found
            mine = _entries(listed, "song")
            report.own = len(mine)
            if len(mine) >= count:
                return own.reply(compress=accepts_gzip(call))

        def navidrome_s() -> HandlerResult:
            """Navidrome's own answer, unchanged."""
            if own is not None:
                return own.reply(compress=accepts_gzip(call))
            return Forward(call)

        term = _term(name)
        resolved: list[CatalogRef] = []  # the artist the fetch found, for its key
        resolved_name: list[str] = []
        name_key = f"{scope}:top:name:{fold(name)}"

        async def fetch() -> tuple[CatalogTrack, ...]:
            ref, credit = artist, name
            if ref is None:  # a name not shown: the first exact match of a catalog search
                results = await search_only(catalog, term, SEARCH_LIMIT, ARTISTS)
                exact = [a for a in results.artists if fold(a.name) == fold(name)]
                if not exact:
                    return ()
                ref, credit = exact[0].ref, exact[0].name
            resolved.append(ref)
            resolved_name.append(credit)
            try:
                songs = await catalog.top_songs(ref.id, TOP_SONGS)
            except CatalogError as exc:
                if exc.kind != "not_found":
                    raise
                return ()  # the catalog has no list for this artist: saved as none
            # The view names no artist items: the artist's own for its songs alone.
            return tuple(
                replace(t, artist_refs=(ref,))
                if not t.artist_refs and fold(t.artist) == fold(credit)
                else t
                for t in songs
            )

        async def save(key: str, songs: tuple[CatalogTrack, ...]) -> None:
            """Saved under the key asked for, the name (a name request: found after a
            restart) and the artist, with the artist's name (an ID request after a
            restart)."""
            assert store is not None
            keys = {key, f"{scope}:top:artist:{resolved[0]}"} if resolved else {key}
            if cid is None:
                keys.add(name_key)
            for each_key in sorted(keys):
                await store.save_songs(each_key, songs)
            if resolved:
                await store.save_name(f"{scope}:top:who:{resolved[0]}", resolved_name[0])

        what = f"artist:{artist}" if artist is not None else f"name:{fold(name)}"
        key = f"{scope}:top:{what}"
        saved = await store.get_songs(key) if store is not None else None
        if saved is not None:  # their covers need no album request, a play no song lookup
            if self.artwork is not None:
                self.artwork.tracks(saved.songs)
            remember = getattr(catalog, "remember", None)
            if remember is not None:
                remember(saved.songs)
        quiet = self._quiet(client)
        songs, report.catalog = await self._saved_for(
            key,
            fetch,
            (saved.songs, saved.fresh) if saved is not None else None,
            save if store is not None else None,
            lambda: quiet or sync(),
            "top song list",
            budget=left(),
        )
        if (  # a list saved under the artist: the name's too, for after a restart
            cid is None
            and key != name_key
            and songs
            and store is not None
            and await store.get_songs(name_key) is None
        ):
            await store.save_songs(name_key, songs)
        if not songs:
            return navidrome_s()
        # Each of the catalog's songs as the library has it (its own entry for the
        # client), else as a catalog song; none twice.
        held = {str(entry.get("id")) for entry in mine}
        recordings = {isrc for entry in mine for isrc in _isrcs(entry)}
        added: list[dict[str, Any]] = []
        natives = 0
        chosen: list[tuple[CatalogTrack, str | None]] = []
        not_completed: list[LibraryAlbum] | None = None  # asked at the first catalog song
        try:
            with anyio.fail_after(left()):  # within the request's one budget
                waiting = merge_twins(songs, self.twins)  # clean/explicit twins
                # Only as many songs as the answer still takes are matched with the library.
                while waiting and len(mine) + len(chosen) < count:
                    room = count - len(mine) - len(chosen)
                    batch, waiting = waiting[:room], waiting[room:]
                    songs_of = await self.library_songs.native(batch, search=native is not None)
                    # (A placeholder that plays an owned song is that song once more.)
                    backing = await self.library_songs.backing(songs_of.values())
                    for track in batch:
                        song = songs_of.get(track.ref)
                        if song is None and (album := album_of_track(track)) is not None:
                            # A song of a catalog album hidden beside an owned album an
                            # administrator chose not to complete (apps never show two
                            # albums of one name): not shown either.
                            if not_completed is None:
                                not_completed = await self._not_completed()
                            if not_completed and not excluding([album], not_completed):
                                continue
                        same = {s for s in (song, backing.get(song or "")) if s}
                        isrc = track.isrc.upper() if track.isrc else None
                        if (
                            same & held
                            or (isrc is not None and isrc in recordings)
                            or any(_same_recording(track, entry) for entry in mine)
                        ):
                            continue  # in Navidrome's own list, or the same recording again
                        held |= same
                        if isrc is not None:
                            recordings.add(isrc)
                        chosen.append((track, song))
                wanted = [song for _, song in chosen if song is not None]
                entries = await self.library_songs.entries(call, wanted) if wanted else {}
                library = await self._library()
        except (TimeoutError, Unknown) as exc:
            log.info("top songs: the library's songs not told (%s)", type(exc).__name__)
            report.catalog += "; the library's songs not told"
            return navidrome_s()
        for track, song in chosen:
            if song is None:
                added += each(
                    [track],
                    lambda t: song_entry(t, library=library, names=known_names(self.shown)),
                    "song",
                )
            elif song in entries:  # (else: a song Navidrome does not give this caller)
                natives += 1
                added.append(entries[song])
        report.songs, report.native = len(added), natives
        if not added:
            return navidrome_s()
        if own is not None and document is not None:
            listed["song"] = [*mine, *added]
            return own.reply(document=document, compress=accepts_gzip(call))
        return subsonic_ok(call, {"topSongs": {"song": added}}, self.server())

    # --- the same rules, for lists made in the background (``new_releases.py``) -----------

    async def discography(
        self, catalog: Catalog, name: str, owned: list[dict[str, Any]]
    ) -> tuple[CatalogRelease, ...]:
        """The releases of the catalog artist a library artist's page shows releases of:
        the artist of that name, among several the one whose releases share the most
        titles with ``owned``, the artist's albums in the library (Navidrome's entries).
        Asked of ``catalog`` (the caller's: at its pace)."""
        return await self._discography(catalog, name, owned)

    async def not_in_library(
        self,
        releases: Iterable[CatalogRelease],
        owned: list[dict[str, Any]],
        shown: Shown | None = None,
    ) -> list[CatalogRelease]:
        """Of ``releases``, one card per album the library does not have, as an artist
        page adds them to ``owned``, the library's albums it shows (Navidrome's entries).
        ``shown``: the caller's selection, as for a selected search - a release in the
        library whose album it hides keeps its card."""
        known, excluded = await self._library_albums(owned)
        return await self._missing_releases(releases, known, shown, excluded=excluded)

    async def in_library(self, refs: list[str]) -> set[str]:
        """The releases among these the library has (committed, or filled into an album)."""
        return set(await self._committed(refs))

    async def library_ids(self) -> Mapping[str, str]:
        """The library's artists by folded name, for the artist references of entries."""
        return await self._library()

    def this_library(self, call: RestCall) -> bool:
        """Whether a list or search is one of the configured library."""
        return self._this_library(call)

    def _quiet(self, client: Client) -> bool:
        """The client is walking artist pages or searching in a burst: no catalog work."""
        guards = (self.artist_sync, self.top_sync, self.search_guard)
        return any(g is not None and g.bursting(client) for g in guards)

    async def _discography(
        self,
        catalog: Catalog,
        name: str,
        owned: list[dict[str, Any]],
        everything: Page | None = None,
    ) -> tuple[CatalogRelease, ...]:
        """The releases of the catalog artist with this name. Several artists of that name:
        of the first three, the one whose releases share the most titles with the library
        (none shared: none). ``everything``: all the artist's albums as Shijhon's service
        account reads them, which decide instead of ``owned`` (the albums one account's
        answer shows) - the saved discography is everyone's, so it must not depend on who
        asked first. When they cannot be read in time, the result is not saved."""
        if not _term(name) or fold(name) in _NOBODY:
            return ()
        wanted = fold(name)
        artists = [
            a
            for a in (await search_only(catalog, _term(name), SEARCH_LIMIT, ARTISTS)).artists
            if fold(a.name) == wanted
        ]
        artists = _unique(artists)
        if not artists:
            return ()
        if len(artists) == 1:
            return await catalog.artist_releases(artists[0].ref.id)
        partial = False
        if everything is not None:
            full = await everything()
            partial = full is None  # (decided by a selection: not kept for others)
            owned = owned if full is None else full
        titles = {title_key(a.get("name")) for a in owned}
        best: tuple[CatalogRelease, ...] = ()
        shared = 0
        for candidate in artists[:3]:
            releases = await catalog.artist_releases(candidate.ref.id)
            partial |= isinstance(releases, PartialReleases)
            count = sum(1 for r in releases if title_key(r.title) in titles)
            if count > shared:
                best, shared = releases, count
        # Unread pages can change which same-name artist wins, even an empty result.
        return PartialReleases(best) if partial else best

    async def _within_budget(
        self,
        key: str,
        work: Callable[[], Awaitable[T]],
        *,
        wait: bool = True,
        stop: anyio.Event | None = None,
        songs_only: bool = False,
        budget: float | None = None,
    ) -> tuple[T | None, str]:
        """``work``'s result if it is ready within the budget, and what happened: cached,
        asked, joined (a running lookup), timed out, failed, superseded (``stop`` was set)
        or skipped. Requests for the same ``key`` share one lookup. With a background task
        group (``spawn``) the lookup goes on after the budget, so the catalog's cache has
        the answer for the next request; at most a few run at a time (a client walking
        every artist page must not queue up catalog work). After the catalog failed (not
        when it was only busy), additions rest for a while. ``wait=False`` only starts the
        lookup (a refresh). Song-only searches (``songs_only``) have one lookup of their own
        at a time, and their failures do not rest the others. ``budget``: less than the
        budget (what is left of a request's)."""
        wait_for = self.budget if budget is None else min(budget, self.budget)
        if self.clock() < self.resting_until:
            if self.clock() < self.limited_until:
                return None, "skipped: the catalog is rate limited"
            return None, "skipped: resting after a failure"
        running = self._running.get(key)
        joined = running is not None
        cached = False
        if running is None:
            lane = [k for k in self._running if (k in self._song_lookups) == songs_only]
            if len(lane) >= (SONG_LOOKUPS if songs_only else MAX_PENDING):
                if not songs_only:  # a client's track lookups: dozens at once, not worth a line
                    log.info("catalog lookup skipped: %d still running", len(lane))
                return None, "skipped: busy"
            if not wait and self.spawn is None:
                return None, "not refreshed"
            answered = self._answered.get(key)
            cached = answered is not None and self.clock() - answered < self.cache_seconds
            running = self._running[key] = (anyio.Event(), [])
            if songs_only:
                self._song_lookups.add(key)
            done, box = running

            async def run() -> None:
                try:
                    box.append(await work())
                    self._succeeded(key)
                except CatalogError as exc:
                    if exc.kind == "rate_limited":
                        self._limited(exc)
                    else:
                        log.info("catalog lookup unavailable: %s", exc.reason)
                    # (Not for a catalog that was only busy: ``CatalogError.busy``.)
                    if exc.kind == "unavailable" and not (songs_only or exc.busy):
                        self.resting_until = max(
                            self.resting_until, self.clock() + self.rest_seconds
                        )
                except Exception as exc:
                    log.warning("catalog lookup failed: %s", type(exc).__name__)
                finally:
                    self._running.pop(key, None)
                    self._song_lookups.discard(key)
                    done.set()

            if self.spawn is None:
                with anyio.move_on_after(wait_for):
                    await run()
                if box:
                    return box[0], "cached" if cached else "asked"
                if not done.is_set():
                    return None, "timed out"
                return None, "rate limited" if self.clock() < self.limited_until else "failed"
            self.spawn(run)
        if not wait:
            return None, "refreshing"
        done, box = running
        with anyio.move_on_after(wait_for):
            await _first(done, stop)
        if box:
            return box[0], "joined" if joined else "cached" if cached else "asked"
        if done.is_set():
            return None, "rate limited" if self.clock() < self.limited_until else "failed"
        if stop is not None and stop.is_set():
            return None, "superseded"
        return None, "timed out"

    def _limited(self, exc: CatalogError) -> None:
        """The catalog is limiting requests: every lookup for additions (song-only searches'
        too) rests for as long as it said, ``RATE_MIN_REST`` at least (``RATE_REST`` when it
        named no time). (While the add-on is left alone after a rate limit, its catalog
        answers this at once, sending nothing.)"""
        if exc.retry_after is not None:
            seconds = max(RATE_MIN_REST, self.rest_seconds, exc.retry_after)
        else:
            seconds = max(RATE_REST, self.rest_seconds)
        log.info(
            "catalog lookup: the catalog is rate limited (%s); resting %.0fs", exc.reason, seconds
        )
        until = self.clock() + seconds
        self.resting_until = max(self.resting_until, until)
        self.limited_until = max(self.limited_until, until)

    def _succeeded(self, key: str) -> None:
        if len(self._answered) > 8192:
            horizon = self.clock() - self.cache_seconds
            self._answered = {k: at for k, at in self._answered.items() if at > horizon}
        self._answered[key] = self.clock()

    # --- de-duplication against the library -------------------------------------------------

    async def _unsettled(self, album_ids: Iterable[Any]) -> set[str]:
        """The owned albums among these that no release completes (none without filling):
        they do not stand for the catalog's editions of them."""
        if self.unsettled is None:
            return set()
        return await self.unsettled(str(a) for a in album_ids if a)

    async def _excluded(self, album_ids: Iterable[Any]) -> set[str]:
        """The owned albums among these that an administrator chose not to complete."""
        if self.excluded is None:
            return set()
        return await self.excluded(str(a) for a in album_ids if a)

    async def _library_albums(
        self, owned: list[dict[str, Any]]
    ) -> tuple[list[LibraryAlbum], list[LibraryAlbum]]:
        """(The library albums an answer's owned albums stand for in edition
        de-duplication - those no release completes aside -, those an administrator chose
        not to complete.)"""
        ids = [a.get("id") for a in owned]
        open_ = await self._unsettled(ids)
        left = await self._excluded(ids)
        known = [library_album(a) for a in owned if a.get("id") not in open_]
        return known, [library_album(a) for a in owned if a.get("id") in left]

    async def _missing_releases(
        self,
        releases: Iterable[CatalogRelease],
        library: list[LibraryAlbum],
        shown: Shown | None = None,
        *,
        excluded: list[LibraryAlbum] | None = None,
    ) -> list[CatalogRelease]:
        """One card per album the library does not have (edition rules). A release in the
        library whose album the caller's selection hides (``shown``: a selected search)
        keeps its card: it stands for that album - unless the answer shows an edition of
        it - and the catalog's other editions of it stay out, as for an album shown.
        ``excluded``: albums an administrator chose not to complete - every catalog release
        of the same name and artist goes first, whatever its edition (``excluding``). The
        release an owned album is shown complete from (its match as it is now, also right
        after Change edition) is the library's, as a written one is."""
        candidates = excluding(releases, excluded or ())
        refs = [str(r.ref) for r in candidates]
        committed = await self._committed(refs)
        completing = await self._completing((), [ref for ref in refs if ref not in committed])
        # (Not written: it stays among the editions, so that the others keep their cards.)
        matched = {ref: (album,) for album, ref in completing.items() if ref not in committed}
        copies = {**committed, **matched}
        known = [*library, *(as_library(r) for r in candidates if str(r.ref) in copies)]
        kept = dedupe_editions(
            [r for r in candidates if str(r.ref) not in committed], known, twins=self.twins
        )
        hidden = await self._hidden(shown, "album", copies)
        if not hidden:
            return kept
        standing: list[CatalogRelease] = []
        stood: set[str] = set()  # one card per library album
        for release in candidates:
            if str(release.ref) in hidden and not stood & set(copies[str(release.ref)]):
                stood |= set(copies[str(release.ref)])
                standing.append(release)
        return _placed(candidates, dedupe_editions(standing, library, twins=self.twins), kept)

    async def _missing_songs(
        self,
        tracks: Iterable[CatalogTrack],
        owned: list[dict[str, Any]],
        shown: Shown | None = None,
        *,
        hidden_albums: set[str] | None = None,
    ) -> list[CatalogTrack]:
        """The songs the library does not have: not linked to a library song, without an
        owned song's ISRC or its title, artist and length; one version of a recording,
        clean/explicit twins merged. A song linked to a library song the caller's
        selection hides (``shown``: a selected search) is kept: it stands for that song -
        unless the answer shows another copy of it - and the catalog's other versions of
        it stay out, as for a song shown. ``hidden_albums``: catalog albums an owned album of
        the answer hides (``_hidden_albums``) - their songs not linked to a library song go."""
        candidates = list(tracks)
        linked = await self._linked([str(t.ref) for t in candidates])
        if hidden_albums:
            candidates = [
                t
                for t in candidates
                if t.album is None or str(t.album) not in hidden_albums or str(t.ref) in linked
            ]
        if not candidates:
            return []
        hidden = await self._hidden(shown, "song", linked)
        standing = [t for t in candidates if str(t.ref) in hidden]
        copies = [*owned, *(_copy_of(t) for t in standing)]
        isrcs = {i for s in copies for i in _isrcs(s)}
        by_title = _songs_by_title(copies)
        kept: list[CatalogTrack] = []
        seen: set[CatalogRef] = set()
        for track in candidates:
            if str(track.ref) in linked or (track.isrc and track.isrc in isrcs):
                continue
            if _has_song(by_title, track):
                continue
            if track.isrc:
                isrcs.add(track.isrc)  # one version of a recording
            if track.ref not in seen:
                seen.add(track.ref)
                kept.append(track)
        merged = merge_twins(kept, self.twins)  # clean/explicit twins
        if not standing:
            return merged
        owned_isrcs = {i for s in owned for i in _isrcs(s)}
        owned_by_title = _songs_by_title(owned)
        stand_ins: list[CatalogTrack] = []
        stood: set[str] = set()  # the library songs stood for
        recordings = set(owned_isrcs)
        for track in standing:
            if (track.isrc and track.isrc in owned_isrcs) or _has_song(owned_by_title, track):
                continue  # the answer shows another copy of it
            copies_of = set(linked[str(track.ref)])
            if copies_of & stood or (track.isrc and track.isrc in recordings):
                continue  # one entry per library song, and per recording
            stood |= copies_of
            if track.isrc:
                recordings.add(track.isrc)
            stand_ins.append(track)
        # Clean/explicit twins as configured, as for the other catalog songs.
        stand_ins = merge_twins(stand_ins, self.twins)
        return _placed(candidates, stand_ins, merged)

    async def _hidden_albums(
        self,
        found: SearchResults,
        owned: list[tuple[Any, LibraryAlbum]],
        left: set[str],
    ) -> set[str]:
        """The catalog albums of a search's songs that an owned album of the answer
        (``owned``: its ID and album) hides and that are not its own: every album of the
        name and artist of one an administrator chose not to complete (``left``), and the
        albums the edition rules give to one shown complete, but the release it is completed
        from (its missing songs are the album's). A song's album is the search's album of
        that ID, else what the song says of it (title, artist, date). One small query, none
        without songs on albums."""
        albums = {str(r.ref): r for r in found.albums}
        refs: set[str] = set()
        for track in found.songs:
            if track.album is None:
                continue
            ref = str(track.album)
            if ref not in albums:
                if (album := album_of_track(track)) is None:
                    continue  # its album cannot be told
                albums[ref] = album
            refs.add(ref)
        ids = {str(ident) for ident, _ in owned if ident}
        if not refs or not ids:
            return set()
        matched = await self._completing(ids, sorted(albums))
        complete = {album for album in matched if album in ids}
        if not left and not complete:
            return set()
        releases = list(albums.values())
        not_completed = [album for ident, album in owned if ident in left]
        remaining = {str(r.ref) for r in excluding(releases, not_completed)}
        hidden = {str(r.ref) for r in releases} - remaining
        own = set(matched.values())  # releases albums are shown complete from
        if complete:
            library = [album for ident, album in owned if ident in complete]
            mine = {matched[album] for album in complete}
            library += [as_library(r) for r in releases if str(r.ref) in mine]
            rest = [r for r in releases if str(r.ref) in remaining]
            hidden |= {str(r.ref) for r in held_by_library(rest, library, twins=self.twins)}
        return (hidden & refs) - own

    async def _not_completed(self) -> list[LibraryAlbum]:
        """Every owned album an administrator chose not to complete (none when unknown)."""
        if self.not_completed is None:
            return []
        try:
            return [LibraryAlbum(title, artist) for title, artist in await self.not_completed()]
        except Exception as exc:
            log.info("albums not completed unavailable: %s", type(exc).__name__)
            return []

    async def _completing(
        self, album_ids: Iterable[Any], release_refs: Iterable[str]
    ) -> dict[str, str]:
        """The owned albums shown complete among these, or completed from one of these
        releases, with the release each is completed from."""
        if self.completing is None:
            return {}
        refs = list(release_refs)
        ids = [str(a) for a in album_ids if a]
        if not refs and not ids:
            return {}
        return await self.completing(ids, refs)

    async def _hidden(
        self, shown: Shown | None, kind: str, copies: Mapping[str, tuple[str, ...]]
    ) -> set[str]:
        """The catalog items among ``copies`` (each with its library songs or albums) none
        of whose library copies the caller's selection shows. None without a selection
        (``shown``), or when the selection cannot be told: those items are the library's
        and stay out, as before."""
        if shown is None or not copies:
            return set()
        try:
            visible = await shown(kind, sorted({c for ids in copies.values() for c in ids}))
        except Exception as exc:
            log.info("search: the selection's %ss not told (%s)", kind, type(exc).__name__)
            return set()
        return {item for item, ids in copies.items() if ids and visible.isdisjoint(ids)}

    async def _committed(self, refs: list[str]) -> dict[str, tuple[str, ...]]:
        """The releases among these the library has, with their albums: its own, and the
        owned album it completes."""
        rows = await self._rows(
            "SELECT ref AS k, album_id AS a, owned_album_id AS b FROM releases", "ref", refs
        )
        return {str(r["k"]): tuple(str(v) for v in (r["a"], r["b"]) if v) for r in rows}

    async def _linked(self, refs: list[str]) -> dict[str, tuple[str, ...]]:
        """The catalog songs among these linked to a library song, with that song."""
        rows = await self._rows(
            "SELECT track_ref AS k, song_id AS a FROM track_links", "track_ref", refs
        )
        return {str(r["k"]): (str(r["a"]),) for r in rows}

    async def _rows(self, query: str, column: str, values: list[str]) -> list[Any]:
        found: list[Any] = []
        for start in range(0, len(values), 500):
            chunk = values[start : start + 500]
            marks = ",".join("?" * len(chunk))
            found += await self.store.fetchall(f"{query} WHERE {column} IN ({marks})", chunk)
        return found

    # --- Navidrome ---------------------------------------------------------------------------

    def _this_library(self, call: RestCall) -> bool:
        folders = folders_read(call)  # (as Navidrome reads them)
        return not folders or str(self.library_id) in folders

    async def _navidrome(self, call: RestCall, *, caller: Caller) -> LibraryAnswer | None:
        """The client's request as Navidrome answers it, uncompressed and read in full."""
        return await library_answer(self.upstream, call, caller=caller)

    async def _album_facts(
        self, call: RestCall, method: str, values: Mapping[str, str]
    ) -> dict[str, dict[str, Any]] | None:
        """Navidrome's ID3 album entries, by ID, of the albums a folder answer shows: the
        request ``call`` (a verified caller's) asked as its ID3 twin ``method``, with
        ``values``. None when it cannot be read: those albums are of unknown type then."""
        try:
            asked = changed(call, {**values, "f": "json"}, name=method)
            answer = await raw_library_answer(self.upstream, asked, max_bytes=32 << 20)
            key = "artist" if method == "getArtist" else "searchResult3"
            found = await answer.parsed(key) if answer is not None else None
        except Exception as exc:
            log.info("album facts unavailable: %s", type(exc).__name__)
            return None
        if found is None:
            return None
        return {str(a["id"]): a for a in _entries(found[1], "album") if a.get("id")}

    async def _service_page(self, artist_id: str) -> dict[str, dict[str, Any]] | None:
        """The ID3 album entries, by ID, of a library artist's page as Shijhon's service
        account reads it (the same for every account); None when it cannot be read."""
        if self.navidrome is None or not artist_id:
            return None
        try:
            answer = await self.navidrome.subsonic("getArtist", [("id", artist_id)])
        except Exception as exc:
            log.info("artist page unavailable: %s", type(exc).__name__)
            return None
        artist = answer.get("artist") if isinstance(answer, dict) else None
        if not isinstance(artist, dict):
            return None
        return {str(a["id"]): a for a in _entries(artist, "album") if a.get("id")}

    def _facts_known(self, albums: list[dict[str, Any]]) -> bool:
        """Whether the facts of every one of these library albums are kept."""
        now = self.clock()
        return all(
            (kept := self._facts.get(str(album.get("id") or ""))) is not None and kept[1] > now
            for album in albums
        )

    async def _described(
        self,
        albums: list[dict[str, Any]],
        facts: Facts,
        *,
        whole: bool,
        wait: float = FACT_WAIT,
    ) -> list[dict[str, Any]]:
        """Directory entries of library albums with what the edition rules read of an
        album and only its ID3 entry says (``_ALBUM_FACTS``; copies: the answer's entries
        stay as they came). Asked of Navidrome (``facts``) unless every album's are kept
        from an earlier answer, for at most ``wait`` seconds (``FACT_WAIT`` at most): an
        album whose facts are not known then is of unknown type, and nothing is kept.

        What the answer tells of an album is kept. ``whole``: the answer lists every album
        it could tell of (an artist's page), so one it leaves out has no facts, and that is
        kept too; else (a search's first rows) an album it leaves out is not known, and
        what was known of it stays."""
        if not self._facts_known(albums):
            found = None
            with anyio.move_on_after(min(wait, FACT_WAIT)):
                found = await facts()
            if found is not None:
                if len(self._facts) + len(albums) > FACTS_KEPT:
                    self._facts.clear()
                until = self.clock() + FACT_SECONDS
                for album in albums:
                    ident = str(album.get("id") or "")
                    entry = found.get(ident)
                    if entry is not None or whole:
                        told = {k: entry[k] for k in _ALBUM_FACTS if entry and k in entry}
                        self._facts[ident] = (told, until)
        described = []
        now = self.clock()
        for album in albums:
            kept = self._facts.get(str(album.get("id") or ""))
            extra = kept[0] if kept is not None and kept[1] > now else {}
            described.append({**album, **extra} if extra else album)
        return described


# --- helpers ------------------------------------------------------------------------------


# All the albums of a library artist's page, as Shijhon's service account reads it (None:
# not read in time).
Page = Callable[[], Awaitable[list[dict[str, Any]] | None]]


class _Once:
    """One read shared by the consumers of one request, within its deadline: the first
    to ask reads, at most ``left()`` seconds; the others wait for that read as long as
    they may. What it found (None: nothing, or not in time) is the answer for all."""

    def __init__(
        self,
        read: Callable[[], Awaitable[dict[str, dict[str, Any]] | None]],
        left: Callable[[], float],
    ) -> None:
        self.read, self.left = read, left
        self.done: anyio.Event | None = None
        self.found: dict[str, dict[str, Any]] | None = None

    async def get(self) -> dict[str, dict[str, Any]] | None:
        if self.done is None:
            self.done = anyio.Event()
            try:
                with anyio.move_on_after(self.left()):
                    self.found = await self.read()
            finally:
                self.done.set()
        else:
            with anyio.move_on_after(self.left()):
                await self.done.wait()
        return self.found

    async def albums(self) -> list[dict[str, Any]] | None:
        found = await self.get()
        return None if found is None else list(found.values())


def _page(call: RestCall) -> tuple[str, str]:
    """(The element, its albums' key) of an artist's page as the request's method answers."""
    return ("directory", "child") if call.name == DIRECTORY else ("artist", "album")


def _artist_directory(directory: Mapping[str, Any]) -> bool:
    """Whether Navidrome's directory is an artist's (its albums, or none): an album's has
    its artist as ``parent``, and songs."""
    children = directory.get("child")
    rows = children if isinstance(children, list) else []
    return "parent" not in directory and all(
        isinstance(row, dict) and row.get("isDir") is True for row in rows
    )


def nobody(name: str) -> bool:
    """A name that stands for no one artist ("Various Artists"), or none at all."""
    return not fold(name) or fold(name) in _NOBODY


def _songs_by_title(songs: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Narrow comparisons to possible matches, keeping every version of each title."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for song in songs:
        if isinstance(song.get("duration"), int) and (key := recording_key(song.get("title"))):
            grouped.setdefault(key, []).append(song)
    return grouped


def _has_song(grouped: dict[str, list[dict[str, Any]]], track: CatalogTrack) -> bool:
    if not grouped:
        return False
    return any(_same_song(track, song) for song in grouped.get(recording_key(track.title), ()))


def _copy_of(track: CatalogTrack) -> dict[str, Any]:
    """The library copy a catalog song stands for, as an answer would show it (its
    placeholder's tags), for the rules that compare catalog songs with the library's."""
    return {
        "title": track.title,
        "artist": track.artist,
        "duration": track.seconds,
        "isrc": [track.isrc] if track.isrc else [],
    }


def _placed[T](candidates: list[T], standing: list[T], others: list[T]) -> list[T]:
    """``others`` in their order, each of ``standing`` before the first of them that came
    after it among the ``candidates``."""
    order = {id(item): n for n, item in enumerate(candidates)}
    placed = list(others)
    for item in standing:
        at = next(
            (n for n, other in enumerate(placed) if order[id(other)] > order[id(item)]),
            len(placed),
        )
        placed.insert(at, item)
    return placed


def _printable(text: str) -> str:
    """A client-given value fit for one log line."""
    return "".join(ch if ch.isprintable() else "?" for ch in text[:64])


_GO_INT = re.compile(r"[+-]?[0-9]+")  # what Go's strconv.ParseInt(text, 10, 64) reads


def _count(value: str | None, default: int) -> int:
    """A requested count as Navidrome reads it (Go's ``ParseInt``, base 10, 64 bits): a
    sign and decimal digits alone - no spaces, no underscores - within a signed 64-bit
    integer; none or unreadable, the default."""
    if not value or _GO_INT.fullmatch(value) is None:
        return default
    digits = value.lstrip("+-").lstrip("0") or "0"
    if len(digits) > 19:  # past 64 bits (and no number Python would refuse to read)
        return default
    number = -int(digits) if value.startswith("-") else int(digits)
    return number if -(2**63) <= number < 2**63 else default


async def _as_tuple[T](found: Awaitable[Iterable[T]]) -> tuple[T, ...]:
    items = await found
    return items if isinstance(items, tuple) else tuple(items)


def _number(value: str | None, default: int) -> str:
    if value is None or value == "":
        return str(default)
    try:
        return str(int(value))
    except ValueError:
        return "invalid"


def _term(query: str | None) -> str:
    """The search term: some clients send an empty query as two quotes."""
    text = _SPACES.sub(" ", (query or "").strip())
    return "" if text in ('""', "''") else text.strip('"').strip().lower()


def _guard_name(songs_only: bool) -> str:
    return "song search guard" if songs_only else "search guard"


def _wanted(call: RestCall) -> dict[str, int]:
    """Requested counts of the types whose first page is asked for; empty for a sync-sized
    request. Unreadable numbers use Navidrome's defaults."""
    wanted: dict[str, int] = {}
    for kind, count_key, offset_key in _TYPES:
        count = _count(call.get(count_key), 20)
        offset = _count(call.get(offset_key), 0)
        if count > MAX_COUNT:
            return {}
        if offset == 0 and count > 0:
            wanted[kind] = count
    return wanted


def _room(found: dict[str, Any], wanted: dict[str, int]) -> bool:
    """Whether Navidrome's search answer leaves room for additions."""
    return any(count > len(_entries(found, kind)) for kind, count in wanted.items())


def _entries(container: dict[str, Any], key: str) -> list[dict[str, Any]]:
    found = container.get(key)
    return [e for e in found if isinstance(e, dict)] if isinstance(found, list) else []


def _unique(artists: Iterable[CatalogArtist]) -> list[CatalogArtist]:
    seen: set[str] = set()
    kept = []
    for artist in artists:
        if str(artist.ref) not in seen:
            seen.add(str(artist.ref))
            kept.append(artist)
    return kept


def _album_rank(release: CatalogRelease, query: str) -> tuple[bool, bool]:
    """The searched artist's releases first; other artists' albums before their singles."""
    exact = query in artist_names(release.artist)
    return not exact, not exact and release.kind in (ReleaseKind.SINGLE, ReleaseKind.EP)


def _kind(entry: dict[str, Any]) -> ReleaseKind | None:
    types = entry.get("releaseTypes")
    for value in types if isinstance(types, list) else []:
        try:
            return ReleaseKind(str(value).lower())
        except ValueError:
            continue
    return ReleaseKind.COMPILATION if entry.get("isCompilation") is True else None


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _clean(entry: dict[str, Any]) -> bool:
    """A clean edition or version, as Navidrome shows it (the album's version, or the
    advisory tag)."""
    return entry.get("explicitStatus") == "clean" or str(entry.get("version")).lower() == "clean"


def library_album(entry: dict[str, Any]) -> LibraryAlbum:
    """A Navidrome album entry, for edition de-duplication."""
    return LibraryAlbum(
        title=str(entry.get("name") or ""),
        artist=str(entry.get("artist") or entry.get("displayArtist") or ""),
        year=_int(entry.get("year")),
        tracks=_int(entry.get("songCount")),
        kind=_kind(entry),
        clean=_clean(entry),
    )


def album_of_song(entry: dict[str, Any]) -> LibraryAlbum:
    """The album of a Navidrome song entry (its size unknown)."""
    artist = entry.get("displayAlbumArtist") or entry.get("artist") or ""
    return LibraryAlbum(
        str(entry.get("album") or ""), str(artist), _int(entry.get("year")), clean=_clean(entry)
    )


def excluding(
    releases: Iterable[CatalogRelease], excluded: Iterable[LibraryAlbum]
) -> list[CatalogRelease]:
    """The releases but those of the same name and artist as an album an administrator
    chose not to complete (apps never show two albums of one name): every edition of that
    name - several of one year with other track counts, clean and explicit ones (a clean
    edition's "(Clean)" that Navidrome adds to the name aside) -, whatever the edition
    rules would merge. Another name ("... (Deluxe Edition)") stays."""
    wanted = [
        (fold(_unversioned(album.title)), artist_names(album.artist), fold(album.artist))
        for album in excluded
    ]
    wanted = [w for w in wanted if w[0]]
    found = list(releases)
    if not wanted:
        return found
    return [
        release
        for release in found
        if not any(
            fold(release.title) == name
            and (artist_names(release.artist) & names or fold(release.artist) == artist)
            for name, names, artist in wanted
        )
    ]


def album_of_track(track: CatalogTrack) -> CatalogRelease | None:
    """A catalog song's album as far as the song tells it (its title, the song's artist and
    date), for the name and edition rules; None without its title."""
    if track.album is None or not track.album_title:
        return None
    return CatalogRelease(
        track.album,
        track.album_title,
        track.artist,
        ReleaseKind.ALBUM,
        track.release_date,
        explicit=track.explicit,
        clean=track.clean,
    )


def _unversioned(name: str) -> str:
    """An album's name without the " (Clean)" Navidrome adds for a clean edition."""
    return name[: -len(" (Clean)")] if name.lower().endswith(" (clean)") else name


def as_library(release: CatalogRelease) -> LibraryAlbum:
    """A catalog release that is in the library (committed or filled)."""
    tracks = release.track_count or len(release.tracks) or None
    return LibraryAlbum(
        release.title, release.artist, release.year, tracks, release.kind, release.clean
    )


async def _first(done: anyio.Event, stop: anyio.Event | None) -> None:
    """Until ``done`` is set, or ``stop`` is."""
    if stop is None:
        await done.wait()
        return
    async with anyio.create_task_group() as tg:

        async def wait(event: anyio.Event) -> None:
            await event.wait()
            tg.cancel_scope.cancel()

        tg.start_soon(wait, done)
        tg.start_soon(wait, stop)


def _unbroken(view: Callable[[RestCall, RequestContext], Awaitable[HandlerResult]]) -> Handler:
    """A failure in the additions must not break the client's search or artist page:
    Navidrome's own answer is used instead."""

    async def handle(call: RestCall, ctx: RequestContext) -> HandlerResult:
        try:
            return await view(call, ctx)
        except Exception as exc:
            log.warning("%s additions failed: %s", call.name, type(exc).__name__)
            return None

    return handle

"""Radio: similar songs and similar artists, of library and catalog items alike.

``getSimilarSongs`` and ``getSimilarSongs2`` (JSON and XML) of a song, album or artist -
a catalog item, a library item by its own ID, or the catalog ID of an item in the library
-, the ``similarArtist`` list of ``getArtistInfo`` and ``getArtistInfo2`` of a catalog
artist, and that list of a library artist's (by its own ID). One rule for every item (the
owner, 2026-11-29): ListenBrainz (unless it is turned off) and Last.fm - asked with the
caller's Last.fm key when the caller chose Last.fm for similar songs on the Playlists page -
name what is similar, their lists in turn (``playlists/similar.py``), and the catalog and
the library say which of it they have (a caller who chose Navidrome's own similar songs
gets Navidrome's answer, for which Shijhon makes no list):

- a song: the songs listed as similar to it, each looked up in the library first (by title,
  for an artist the library has): its only song of that artist and title that Shijhon links
  to a catalog song (a placeholder, a song of a matched release) is that catalog recording,
  with no search. Else in the catalog (a search for its artist and title, the recording
  chosen by the rules discovery mixes use), else the library's song of that artist and
  title (saved by its library ID, so that a saved list needs no search; ``LIBRARY_SONG``).
  A song with fewer than a handful is
  filled up with its artist's radio. A library song Shijhon
  links to a catalog song (a placeholder, a song of a matched release) is that catalog
  song: one list for both. Another library song is named by its artist and title in the
  library, its list saved under those names;
- an artist, and an album (its artist): the artist's top songs in the catalog, then those
  of the artists listed as similar, a few of each in turn; a compilation's (marked as one
  by Navidrome or the catalog, or with no artist of its own): its leading performers' and
  those of the artists similar to them (one performer: that performer's radio);
- similar artists: the artists listed, as the library's artist of that name, else the
  catalog's.

A song the library has (an owned one, a placeholder) is the library's own entry for the
caller, the others are catalog songs as a search shows them; none twice, up to the
requested count. The saved list is shared. Each caller's hidden songs, albums and artists
drop out of the suggestions, including one-star ratings when enabled. A song's radio
allows four songs by its lead artist and two per other lead artist. An artist's or
album's radio keeps its own spread. For an item in the library, Navidrome's answer fills up a radio
shorter than the count, after its songs (none twice, never the item itself) - waited for
briefly when the radio has a first page of songs (``OWN_FILL``), asked to its end in the
background and remembered for a while for the caller (``OWN_SECONDS``) -, and is the whole
answer when nothing is known; a library artist's info is Navidrome's, its similar artists
the listed ones followed by Navidrome's own (also asked for by an album's or a song's ID,
or by the catalog ID of an artist the library has). Nothing is made or shown for
a library item the caller cannot see: the caller's own request to Navidrome for the item
(``getSong``, ``getAlbum`` or ``getArtist``; for artist info, Navidrome's answer itself)
proves it can, each time, before a saved list is read or anything is asked; only the kind
of item an ID is, is remembered. A catalog song's own lookup waits for its list's making,
past the guards.

These are views. A list is saved like discographies and top songs (the same table; its own
age, ``[search] radio_max_age_days``): a saved one answers at once and is refreshed in the
background when old. A list of nothing is never saved (``Discographies``): it is made again
when asked. A request for fewer songs than a whole list holds gets them picked at
random from its top (``[search] radio_varied_picks``, ``VARIED_TOP``). Only a radio without
one waits: until the beginning of its list, in the list's order, holds the requested count
of songs the caller is shown - after ``PAGE_AFTER`` seconds of lookups, a first page
(``FIRST_PAGE``) -, and at most for the budget of the other views, when it is answered with
the beginning known by then (a song still looked up keeps its place) - for a song's radio
with nothing known by then, its artist's own top songs, asked at once as its making begins
(``_early``: the beginning of the artist's radio that fills up a song the sources know
little of). A song's radio whose sources' songs are all known and too few (``_List.thin``)
does not wait for that artist's radio: it is answered at once with them, then the artist's
top songs. An artist's info never waits for its similar artists (resolving them takes up to
15 catalog searches) and is answered with none (a library artist's: with Navidrome's info
unchanged, asked meanwhile). The list is completed in the background and saved for the next
request. A radio's add-on requests have a rank of their own (``pacing.RADIO``): after a
listener's play and other requests, those of a list nobody waits for after the listeners'
background work too (also those already waiting there); and they take a turn only while
half the add-on's burst is left after it (``pacing.Urgency.yields``), so a play or a search
finds one at once. The catalog requests of all lists go half as many at once as the
catalog's own limit lets go without waiting (an add-on's request burst; ``LOOKUPS`` for a
catalog that declares none), and never more than ``MOST_LOOKUPS``, a list's in its order.
An artist's radio is the same list whatever their number. A lookup the catalog keeps
turning away busy does not fail its list: it is done again once the list's others are, and
left out when still busy then (``LATER_SECONDS``). Once another lookup of the list was
answered (the catalog answers), one the catalog does not answer in time or answers with
the add-on's error is left out at once, never asked again; and a rate limit (or a "not
ready yet" longer than busy) ends the list's remaining lookups, keeps what was found and
rests radio's catalog lookups for as long as it said (``Radio._limited``). The same
failure before any lookup was answered, or a refusal, fails the list. Meanwhile all
radios' lookups go fewer at once (``Radio._slowed``). Such a list is saved as incomplete:
shown at once, and made again on a request once it is half an hour old
(``discographies.STALE_REMAKE_SECONDS``), never while radio rests (only over a saved list it
holds more than). A list made again makes again what it is made of (similar artists, an artist's
radio, top songs) when that is past its age, keeping the old when that fails. Nothing is
asked while a client walks artist pages or trips the search guard, for a while after the
catalog failed (not after it was only busy: an add-on's "not ready yet" that says so, asked
again within its time by the catalog itself), for a while after the sources of a kind of
list failed (those made with Last.fm and those made without it rest apart), for a caller
without a Last.fm key while ListenBrainz is off, or for one who chose Navidrome's own
similar songs. A key Last.fm refuses (its account lacks Last.fm Pro) is no failure: its
caller is treated as one without a key, also by the request that learns of the refusal. An
artist named by a joined credit the catalog has no artist of (``_parts``) is the artists of
its names that the catalog has.

Three kinds of list are saved for an item, by the ending of their keys. Made with Last.fm
alone (no ending): for a caller with a key while ListenBrainz is off, and while
ListenBrainz's part is still to come - such a caller never waits for ListenBrainz, which is
asked in the background, and lists saved before ListenBrainz was added are of this kind
too. Made with both (``WITH_LISTENBRAINZ``): what callers with a key are shown while
ListenBrainz is on; when only a list of Last.fm alone is saved, it is shown and
ListenBrainz's part is added to it in the background (``_enrich_soon``): its similar songs,
or artists, looked up in the catalog and taken in turn with the list's, saved as the list
made with both - nothing asked of Last.fm again. Made without Last.fm
(``WITHOUT_LASTFM``): for a caller without a key, who waits for ListenBrainz (the only
source) within the request's budget, and is never shown Last.fm's songs. Whenever there is
nothing to show - and for JSONP and HEAD - the answer is the one from before: Navidrome's
own answer for similar songs (empty for a catalog item not in the library; for a library
item the radio was asked for, waited for within the request's budget, else empty:
Navidrome asks its own agents for each similar artist in turn, which can take a minute;
remembered for the next request once it comes), and an empty list of a catalog artist's
similar artists or a library artist's info as Navidrome gives it. Nothing is written to the
library.

Credentials are checked before any work (a library artist's info asks Navidrome, which
checks them itself, while they are checked). Every request is logged without the names it
is about.
"""

from __future__ import annotations

import json
import logging
import math
import random
import time
from collections import Counter, OrderedDict
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, replace
from itertools import islice
from typing import Any, Protocol

import anyio
from pydantic import SecretStr

from shijhon.access import AccessService, Principal
from shijhon.artist_lists.names import maybe_joined
from shijhon.artist_lists.names import split as split_names
from shijhon.catalog.addon import IDENTITY_CHANGED
from shijhon.catalog.base import ARTISTS, TRACKS, Catalog, CatalogError, client_artwork_template
from shijhon.catalog.base import scope as catalog_scope
from shijhon.catalog.base import search as search_only
from shijhon.catalog.editions import merge_twins
from shijhon.catalog.model import CatalogArtist, CatalogRef, CatalogTrack, ReleaseKind, Twins
from shijhon.delivery import pacing
from shijhon.matching.normalize import (
    artist_names,
    core_title,
    credited_names,
    featured_names,
    fold,
    same_artist,
    same_title,
)
from shijhon.navidrome.client import NavidromeError
from shijhon.playlists.listenbrainz import ListenBrainz, ListeningUnavailable
from shijhon.playlists.repository import Repository
from shijhon.playlists.resolve import choose, searched
from shijhon.playlists.similar import (
    KeyRefused,
    Listed,
    Similarity,
    SimilarUnavailable,
    in_turn,
)
from shijhon.proxy.app import Handler, HandlerResult, Reply, RequestContext
from shijhon.proxy.auth import Caller, CheckFailed
from shijhon.proxy.params import RestCall
from shijhon.proxy.responses import empty_answer, subsonic_ok
from shijhon.taste.logs import Exposure, TasteLogs
from shijhon.taste.steering import Hidden, Steering
from shijhon.views.additions import (
    _NOBODY,
    SEARCH_LIMIT,
    TOP_SONGS,
    CatalogAdditions,
    _count,
    _printable,
    _term,
)
from shijhon.views.answers import LibraryAnswer, accepts_gzip, raw_library_answer
from shijhon.views.bursts import Burst, Bursts, Client
from shijhon.views.discographies import Named
from shijhon.views.entries import artist_entry, each, song_entry
from shijhon.views.ids import CatalogId, album_id, artist_id, song_id
from shijhon.views.library_songs import CANDIDATES, NOT_FOUND, Unknown, as_caller, isrcs
from shijhon.views.shown import ShownArtists

log = logging.getLogger(__name__)
Spawn = Callable[[Callable[[], Coroutine[Any, Any, None]]], None]

SONG_COUNT = 50  # getSimilarSongs' count when a client names none (Navidrome's default)
ARTIST_COUNT = 20  # ... getArtistInfo's
RADIO_SONGS = 50  # the songs of a saved list at most
SEED_SONGS = 4  # songs by the seed's lead artist in a song radio
OTHER_SONGS = 2  # ... by each other lead artist
SIMILAR_TRACKS = 50  # similar songs of a song, of both sources: a catalog search each
SIMILAR_ARTISTS = 15  # similar artists of an artist, of both sources
TITLES = 5  # an artist's top songs that tell ListenBrainz who it is
FEW_SONGS = 10  # a song's list with fewer is filled up with its artist's radio
OWN_SONGS = 10  # an artist's own top songs in its radio
THEIR_SONGS = 5  # ... and each similar artist's
# Catalog requests of one list at a time, for a catalog that declares no limit of its own
# (an add-on's catalog takes as many as its request limit lets go at once: its burst).
LOOKUPS = 2
# ... and at most, whatever its burst: an add-on may answer only so many requests at once
# (8, say, shared with its preparations; beyond, "busy"), and listeners' plays and searches
# share them. Five: what the default burst gives, and the count apps often ask for, found
# in one round of searches.
MOST_LOOKUPS = 5
# A lookup the catalog turned away busy (the add-on full, its own retries within the
# catalog's time run out) does not end its list: it is done again once the list's other
# lookups are, for ``LATER_SECONDS`` at most together (``LATER_PAUSE`` after each busy
# answer), and left out when still busy then. One the catalog did not answer in time or
# answered with the add-on's error, once another of the list's lookups was answered, is
# left out at once (an add-on failing under load is not asked more). Meanwhile the radios'
# lookups go half as many at once (one at least), halved again at most every
# ``SLOWER_AFTER`` seconds, until ``BUSY_CALM`` seconds pass without such an answer: an
# add-on's search may take several of its calls at once (the extension bridge asks one for
# each kind of item it searches).
LATER_SECONDS = 60.0
LATER_PAUSE = 1.0
SLOWER_AFTER = 5.0
BUSY_CALM = 60.0
# The radios' searches of the library by title at a time (half of what the views send
# Navidrome at once, ``views/library_songs.py``).
TITLE_SEARCHES = 2
# A radio not saved yet answers once the requested count of its first songs is known, in
# the list's order - after this many seconds, once this many are (its first page; the count,
# when smaller) - rather than waiting for the whole list: a quick catalog gives the whole
# count at once, a slow one a first page soon.
FIRST_PAGE = 10
PAGE_AFTER = 1.0
# An app asking a whole list for fewer songs than it holds gets them picked at random from
# its top (``[search] radio_varied_picks``): the first this many songs, or twice the count
# asked for when that is more (all of a list of 50 from a count of 25). The lists are in
# order of similarity, which falls off down a list: the top 20 of 50 keep picks close to
# the item, and are four times the five songs an app often asks for, so its requests
# overlap little.
VARIED_TOP = 20
# Lists made at a time, of each kind: a radio someone asked for never waits behind the
# similar artists of the pages a client opened, nor the other way round.
BUILDS = 2
# Seconds an artist's info waits, at most, for the catalog to say who it is now (a saved
# list is the catalog's as it identifies itself): never for the similar artists, which
# are made in the background for the page's next view.
INFO_WAIT = 1.0
# Of a request's budget, what is kept for telling which songs the library has (at most; a
# quarter of a smaller budget): a list is waited for until then.
ENTRY_SECONDS = 2.0
REST_SECONDS = 60.0  # nothing is asked for this long after the sources or the catalog failed
# ... and after the catalog's rate limit that names no time: an add-on's provider limits its
# searches for minutes, and each search tried meanwhile costs it several requests.
RATE_REST = 300.0
# Navidrome's own similar songs fill up a radio's list shorter than the count: waited for
# this long at most when the list has a first page of songs to show (``FIRST_PAGE``; else
# within the request's budget). Navidrome asks its own agents for each similar artist in
# turn, which can take a minute: its answer is asked to its end in the background
# (``OWN_LIMIT`` at most, once for all who wait for it) and remembered for the caller, the
# item and the request's form for ``OWN_SECONDS`` (``OWN_BYTES`` of answers at most, the
# oldest forgotten first), so the next request has it at once.
OWN_FILL = 1.5
OWN_LIMIT = 90.0
OWN_SECONDS = 300.0
OWN_BYTES = 16 * 1024 * 1024
# The endings of the keys of the lists made without Last.fm (for a caller without a key),
# and of those made with both (a list made with Last.fm alone has none).
WITHOUT_LASTFM = ":listenbrainz"
WITH_LISTENBRAINZ = ":both"
ENRICHMENTS = 2  # lists that get ListenBrainz's part at a time
TOKEN_MARK = "radio:listenbrainz:token"  # noqa: S105 (a key: which token the lists had)
# What an ``Artist`` (getArtistInfo's similar artists) has of an ``ArtistID3``'s fields.
_ARTIST = ("id", "name", "coverArt", "artistImageUrl")
# What kind of item a library ID is (a song, an album, an artist), remembered for this many
# IDs at most: the caller's one request that proves it can see the item is then of that
# kind. (An artist's name for an album's or a song's ID, too, once Navidrome showed the
# caller its info.)
KINDS_REMEMBERED = 5000
NAME_SECONDS = 600.0
# A compilation's radio is that of its leading performers, this many, in turn.
PERFORMERS = 3
# The catalog key of a song in a saved list that only the library has (no catalog key
# starts with a hyphen): its ID is the library's song ID.
LIBRARY_SONG = "-library"
# What each kind of library item is asked as, for the caller, and the answer's element.
_ASKED = {"song": "getSong", "album": "getAlbum", "artist": "getArtist"}


@dataclass(frozen=True)
class Seed:
    """What a radio starts from: an artist (and, for a compilation, the other leading
    performers), or a song - a catalog song (``song``: its list's key; the catalog's song
    itself, ``track``, is asked for only when the list is made) or a library song by its
    names (``title``)."""

    artist: str  # one artist's name: the first one of a credit that names several
    ref: CatalogRef | None = None  # that artist's catalog item, when known
    track: CatalogTrack | None = None  # the song as the catalog has it, once asked for
    credit: str = ""  # a song's credit without its featured artists ("A & B")
    title: str = ""  # a song's title (a song of the catalog's or of the library's)
    isrc: str | None = None  # ... and its recording, when known
    song: CatalogRef | None = None  # the catalog song the radio is of
    others: tuple[str, ...] = ()  # a compilation's other leading performers

    @property
    def of_song(self) -> bool:
        return self.song is not None or bool(self.title)


class _Save[T](Protocol):
    """How a list is saved (``Discographies.save_songs``, ``save_artists``)."""

    def __call__(
        self, key: str, items: tuple[T, ...], /, *, stale: bool = ...
    ) -> Awaitable[None]: ...


class _NotTold(Exception):
    """Navidrome did not say what a library item is (no answer, or an error)."""


class _Postponed(Exception):
    """Adding ListenBrainz's part waits for a later request (the reason is the message)."""


class _List[T]:
    """A list being made: what is known of it so far, in its order."""

    def __init__(self) -> None:
        self.done = anyio.Event()
        self.found: list[T | None] = []
        self.seed_artist = ""  # the lead of a song, also for requests joining this build
        # Made with Last.fm alone while ListenBrainz's part is still to come: saved as such,
        # and ``after`` adds that part in the background (for the client that asked).
        self.waiting = False
        self.after: Callable[[Client], Awaitable[None]] | None = None
        # False: made from what ListenBrainz found while its token was refused or changed:
        # shown, not saved.
        self.kept = True
        self.unresolved: set[int] = set()  # positions of ``found`` still being looked up
        self.waiters = 0  # requests waiting for it now
        # How urgent all its add-on requests are, also those already waiting at the add-on's
        # limit: a radio's a client waits for (after the client's other requests) while a
        # request waits for it, else background work; always leaving half the add-on's burst
        # to the others (``pacing.Urgency.yields``).
        self.urgency = pacing.Urgency(pacing.WARM, yields=True)
        self.complete = False  # made to its end (not failed partway)
        # Lookups left out because the catalog stayed busy, failed them or said to wait: such
        # a list is saved as incomplete (shown at once, made again once STALE_REMAKE_SECONDS old).
        self.skipped = 0
        # Known before anything of the list is: shown only when the time is up with nothing
        # else known (a song's radio: its artist's own top songs, ``Radio._early``).
        self.early: tuple[T, ...] = ()
        self.early_pending = False  # ... still being asked for
        # The sources' songs are all known, too few to fill a request: the rest is the
        # artist's radio, being made (a request answers at once with them and ``early``).
        self.thin = False
        self.begun: float | None = None  # when its lookups began (the clock's)
        self._changed = anyio.Event()

    def join(self) -> None:
        """A request waits for it: its requests are a radio's a client waits for."""
        self.waiters += 1
        if self.waiters == 1:
            self.urgency.level = pacing.RADIO
            self.urgency.changed()

    def leave(self) -> None:
        """A request no longer waits: with none left, its requests are background work, also
        those waiting at the add-on's limit now (they go after any listener's)."""
        self.waiters -= 1
        if self.waiters == 0:
            self.urgency.level = pacing.WARM
            self.urgency.changed()

    def so_far(self) -> tuple[T, ...]:
        return tuple(item for item in self.found if item is not None)

    def head(self) -> tuple[T, ...]:
        """What is known before the first position still being looked up: the beginning
        of the list as it will be."""
        end = min(self.unresolved, default=len(self.found))
        return tuple(item for item in self.found[:end] if item is not None)

    def changed(self) -> None:
        """Something was found, or the list is done: those waiting look again."""
        self._changed.set()
        self._changed = anyio.Event()

    async def first_page(
        self, measure: Callable[[tuple[T, ...]], int], count: int, clock: Callable[[], float]
    ) -> None:
        """Until the list's beginning holds ``count`` items (``measure``) - or, once its
        lookups have gone on for ``PAGE_AFTER`` seconds, its first page, or what a list too
        thin to fill a request has (``thin_ready``) - or it is done."""
        page = min(count, FIRST_PAGE)
        while not self.done.is_set():
            held = measure(self.head())
            if held >= count:
                return
            changed = self._changed
            if (held >= page or self.thin_ready()) and self.begun is not None:
                rest = self.begun + PAGE_AFTER - clock()
                if rest <= 0:
                    return
                with anyio.move_on_after(rest):
                    await changed.wait()
            else:
                await changed.wait()

    def thin_ready(self) -> bool:
        """The sources' songs are all known and too few, the artist's top songs are asked
        for, and there is something to show: a request need not wait for the rest."""
        return self.thin and not self.early_pending and bool(self.head() or self.early)

    async def until(self, measure: Callable[[tuple[T, ...]], int], target: int) -> None:
        """Until the list's beginning holds ``target`` items (``measure``), or it is done."""
        while not self.done.is_set() and measure(self.head()) < target:
            await self._changed.wait()


class _InOrder:
    """Positions of a list take their turns for the catalog in the list's order, whatever
    they look up first (the library): the list's beginning is asked for first."""

    def __init__(self, count: int) -> None:
        self._gates = [anyio.Event() for _ in range(count + 1)]
        self._gates[0].set()
        self._passed: set[int] = set()
        self._next = 0  # every position before it has passed

    def passed(self, at: int) -> None:
        """Position ``at`` has its turn, or needs none: once every position before the next
        one has too, that one may take its own."""
        self._passed.add(at)
        while self._next in self._passed:
            self._next += 1
            self._gates[self._next].set()

    @asynccontextmanager
    async def turn(self, at: int, slots: pacing.Turns) -> AsyncIterator[None]:
        await self._gates[at].wait()
        async with slots.turn():
            self.passed(at)
            yield


# Whose Navidrome's own answer is, for which item and in which form: the caller, the
# request's name, the item's library ID, its format and its count.
type _OwnKey = tuple[str, str, str, str, str]


class _OwnAsked:
    """Navidrome's own answer being asked for: whether it came (None: Navidrome cannot be
    reached), and when the asking ended."""

    def __init__(self) -> None:
        self.done = anyio.Event()
        self.came = False
        self.answer: LibraryAnswer | None = None


def _copied(answer: LibraryAnswer) -> LibraryAnswer:
    """The answer as it came, read anew (a document read from it may be changed)."""
    return LibraryAnswer(answer.status, answer.headers, answer.body)


def _track_lead(track: CatalogTrack) -> str:
    names = track.artists or credited_names(track.artist, len(track.artist_refs), track.title)
    return fold(_lead(names[0] if names else track.artist))


def _allowance(lead: str, seed: str) -> int:
    return SEED_SONGS if lead and lead == seed else OTHER_SONGS


def _song_pool(songs: tuple[CatalogTrack, ...], artist: str) -> tuple[CatalogTrack, ...]:
    """When two sources together exceed the saved list size, drop excess repeats first.
    Keep the source order and any spare songs that could replace hidden ones."""
    excess = len(songs) - RADIO_SONGS
    if excess <= 0:
        return songs
    seed = fold(artist)
    counts: Counter[str] = Counter()
    repeats = []
    for i, song in enumerate(songs):
        lead = _track_lead(song)
        counts[lead] += 1
        if counts[lead] > _allowance(lead, seed):
            repeats.append(i)
    drop = set(repeats[-excess:])
    return tuple(song for i, song in enumerate(songs) if i not in drop)[:RADIO_SONGS]


class _Picks:
    """A single caller's radio. Only visible songs use an artist's allowance."""

    def __init__(self) -> None:
        self.hidden = Hidden()
        self.seed_artist: str | None = None  # folded name, None for artist or album radio
        self.artists: Counter[str] = Counter()
        self.excluded: set[str] = set()  # native IDs of hidden catalog songs, for the fill

    def full(self, lead: str) -> bool:
        return self.seed_artist is not None and self.artists[lead] >= _allowance(
            lead, self.seed_artist
        )

    def accepts(self, entry: dict[str, Any]) -> bool:
        if self.hidden:
            song = str(entry.get("id") or "")
            if song in self.excluded or self.hidden.hides(
                song, str(entry.get("albumId") or ""), (str(entry.get("artistId") or ""),)
            ):
                return False
            for field in ("artists", "albumArtists"):
                for artist in entry.get(field) or ():
                    if not isinstance(artist, dict):
                        continue
                    if artist.get("id") in self.hidden.artists:
                        return False
                    if (
                        self.hidden.artist_names
                        and fold(artist.get("name")) in self.hidden.artist_names
                    ):
                        return False
            if (
                self.hidden.artist_names
                and artist_names(entry.get("artist")) & self.hidden.artist_names
            ):
                return False
        if self.seed_artist is not None:
            lead = fold(_lead(_first_named(entry) or str(entry.get("artist") or "")))
            if self.full(lead):
                return False
            self.artists[lead] += 1
        return True


class RadioReport:
    """One request for the instance log: never an artist's name or a title."""

    def __init__(self, call: RestCall, what: str) -> None:
        self.method = call.name
        self.client = _printable(call.client) or "?"
        self.what = what
        self.list = "not asked"
        self.shown = 0
        self.native = 0  # ... of them the library's own entries
        self.filled = 0  # ... of them Navidrome's own answer's, after the list's
        self.started = time.perf_counter()
        self.item: str | None = None  # the item's ID in the library, when it has one
        self.own_asked = False  # Navidrome's own answer asked for (in time or not)
        # The caller's own request for the item proved it sees it (the item was told).
        self.seen = False
        self.exposed: list[str] = []  # the IDs of the songs the radio's list showed
        self.picks = _Picks()

    def __str__(self) -> str:
        return (
            f"{self.method} c={self.client}: {self.what}; list {self.list};"
            f" {self.shown} shown ({self.native} as the library's,"
            f" {self.filled} of Navidrome's own);"
            f" {time.perf_counter() - self.started:.2f}s"
        )


class Radio:
    def __init__(
        self,
        catalog: Catalog | None,
        additions: CatalogAdditions,
        *,
        enabled: bool = True,
        varied: bool = True,
        native: Callable[[CatalogId], Awaitable[str | None]] | None = None,
        shown: ShownArtists | None = None,
        sync: Bursts | None = None,
        spawn: Spawn | None = None,
        server: Callable[[], dict[str, object]] = dict,
    ) -> None:
        self.catalog = catalog
        # The other views' budget, saved lists, library songs and guards: one of each.
        self.additions = additions
        self.enabled = enabled  # ``[search] radio``
        self.varied = varied  # ``[search] radio_varied_picks``
        self.native = native  # the native ID of a catalog item in the library
        self.shown = shown
        # Many different lists that would be asked for within a short time: a client
        # walking pages (the artist pages' settings, counted apart).
        self.sync = sync
        self.spawn = spawn  # background work for the app's lifetime
        self.server = server  # Navidrome's envelope fields
        self.clock = additions.clock
        # Set once playlists are there: Last.fm and ListenBrainz, and the Last.fm key of an
        # account (None: it connected none).
        self.similarity: Similarity | None = None
        self.key_of: Callable[[str], Awaitable[Choice]] | None = None
        self.resting_until = 0.0  # (the catalog failing: nothing is asked)
        # ... Last.fm's lists (and those made with both), after no source answered for one
        # of them,
        self.lastfm_resting_until = 0.0
        # ... and the lists made without Last.fm, after no source answered for one of them
        # (ListenBrainz failing for a caller without a key never holds Last.fm's lists).
        self.listening_resting_until = 0.0
        self._enriching: set[str] = set()  # the lists getting ListenBrainz's part now
        # The ListenBrainz token (its fingerprint) the saved lists made with ListenBrainz
        # were checked against; another one forgets them (``_token_check``).
        self._token_seen: str | None = None
        self._token_lock = anyio.Lock()
        self._making: dict[str, _List[Any]] = {}  # the lists being made, by their keys
        self._kinds: dict[str, str] = {}  # ... and what each is: songs, or artists
        # What kind of item each library ID seen is (``KINDS_REMEMBERED``), and the artist
        # an album's or a song's ID stands for in artist info (until when).
        self._kind_of: dict[str, str] = {}
        self._artist_of: dict[str, tuple[str, float]] = {}
        # The catalog requests of all lists at once: half of what the catalog's own limit
        # lets go without waiting, so that a listener's play or search finds room
        # (``_slots``).
        self._limit = pacing.Turns(LOOKUPS, "waiting for the radio's turn at the catalog")
        # ... fewer while the catalog answers busy (``_slowed``): how many, until when, and
        # when they were last halved.
        self._busy_total: int | None = None
        self._calm_at = 0.0
        self._slowed_at = -math.inf
        # The radios' searches of the library by title, a few at a time apart from the views'
        # requests to Navidrome (``LibrarySongs.titled``): those that tell which songs a
        # caller is shown never wait behind them.
        self._title_searches = anyio.CapacityLimiter(TITLE_SEARCHES)
        # Navidrome's own answers for library items, remembered (until when) and being asked
        # for (``_own_answer``).
        self._own_kept: OrderedDict[_OwnKey, tuple[float, LibraryAnswer]] = OrderedDict()
        self._own_bytes = 0
        self._own_asking: dict[_OwnKey, _OwnAsked] = {}
        # The exposure log (``taste/logs.py``): the songs a radio showed, by account.
        self.exposures: TasteLogs | None = None
        self.steering: Steering | None = None

    def handlers(self, ids: Handler | None = None) -> dict[str, Handler]:
        """``getSimilarSongs`` and ``getSimilarSongs2``; a request left alone goes to ``ids``
        (catalog IDs in any method: the library's item, or Navidrome's empty answer; a
        library item's own ID goes to Navidrome as it is)."""

        async def similar(call: RestCall, ctx: RequestContext) -> HandlerResult:
            try:
                found = await self.songs(call, ctx)
            except CheckFailed:  # no verdict on the credentials: the proxy's error
                raise
            except Exception as exc:
                log.warning("%s failed: %s", call.name, type(exc).__name__)
                found = None
            if found is None and ids is not None:
                return await ids(call, ctx)
            return found

        return {"getSimilarSongs": similar, "getSimilarSongs2": similar}

    def artist_info(self, handler: Handler | None) -> Handler:
        """``getArtistInfo`` and ``getArtistInfo2`` of a library artist - by its own ID, by
        the ID of an album or a song of the library (Navidrome's info of that one's artist),
        or by the catalog ID of an artist the library has: its similar artists merged into
        Navidrome's answer (``library_info``); any other request goes to ``handler`` (a
        catalog artist's info, else Navidrome)."""

        async def info(call: RestCall, ctx: RequestContext) -> HandlerResult:
            try:
                found = await self.library_info(call, ctx)
            except CheckFailed:
                raise
            except Exception as exc:
                log.warning("%s failed: %s", call.name, type(exc).__name__)
                found = None
            if found is not None:
                return found
            return await handler(call, ctx) if handler is not None else None

        return info

    # --- similar songs ----------------------------------------------------------------------

    async def songs(self, call: RestCall, ctx: RequestContext) -> HandlerResult:
        """A radio from a catalog item, or from a library item (by its own ID, or by the
        catalog ID of an item in the library). None: the answer from before (Navidrome's,
        for the item's native ID; its empty answer for a catalog item not in the library)."""
        catalog = self.catalog
        if not self._on() or catalog is None:
            return None
        if call.fmt == "jsonp" or call.http_method == "HEAD":
            return None
        ident = call.get("id") or ""
        cid = CatalogId.parse(ident)
        if cid is not None and cid.ref.catalog != catalog.key:
            return None
        if cid is None and (not ident.strip() or ident.startswith("sh.")):
            return None  # no item, or one Navidrome never has
        count = _count(call.get("count"), SONG_COUNT)
        if count <= 0:
            return None
        caller = await ctx.caller()
        if caller is None:
            return None  # Navidrome answers with its own credential error
        key, asks = await self._choice(caller)
        if not asks:
            return None
        report = RadioReport(call, "a library item")
        principal = ctx.kept.get("shijhon.principal")
        if isinstance(principal, Principal) and self.steering is not None:
            report.picks.hidden = self.steering.hidden_now(principal.user_id)
        deadline = self.clock() + self.additions.budget  # one budget for the whole request
        try:
            with pacing.urgent(_radio()):  # (its own lookups: the item's, its seed's)
                found = await self._songs(
                    call, catalog, cid, ident, count, caller, key, report, deadline
                )
                if found is None and self._refused(key) and self._listening():
                    # Last.fm refused the key as the list was made: what a caller without a
                    # key gets, within what is left of the budget.
                    report.list += "; the key refused, then"
                    first = report.list
                    found = await self._songs(
                        call, catalog, cid, ident, count, caller, None, report, deadline
                    )
                    report.list = f"{first} {report.list}"
                if found is None and report.item is not None:
                    found = await self._own(call, cid, report, deadline, caller.username)
                if (
                    found is not None
                    and report.exposed
                    and self.exposures is not None
                    and isinstance(principal, Principal)
                ):
                    self.exposures.exposed(
                        principal.user_id,
                        "radio",
                        ident,
                        [Exposure(song, {"position": n}) for n, song in enumerate(report.exposed)],
                    )
                return found
        finally:
            log.info("%s", report)

    async def _own(
        self,
        call: RestCall,
        cid: CatalogId | None,
        report: RadioReport,
        deadline: float,
        user: str,
    ) -> HandlerResult:
        """Navidrome's own answer for the library item, when the radio has nothing to show:
        within what is left of the request's budget (``ENTRY_SECONDS`` at least, unless it
        was waited for already) - Navidrome asks its own agents for each similar artist in
        turn, which can take a minute -, else its empty answer (``_own_answer``: remembered
        for the next request once it comes). None (the request goes to Navidrome as before)
        when Navidrome cannot be reached."""
        assert report.item is not None
        wait = max(0.0, deadline - self.clock())
        if not report.own_asked:  # (else waited for while the list's songs were told)
            wait = max(ENTRY_SECONDS, wait)
        report.own_asked = True
        own, late = await self._own_answer(
            call, cid, report.item, user, wait, report, shared=report.seen
        )
        if own is not None:
            return own.reply(compress=accepts_gzip(call))
        if not late:
            return None
        report.list += "; Navidrome's own answer not in time: an empty list"
        element = "similarSongs2" if call.name == "getSimilarSongs2" else "similarSongs"
        return empty_answer(call, element, self.server())

    async def _songs(
        self,
        call: RestCall,
        catalog: Catalog,
        cid: CatalogId | None,
        ident: str,
        count: int,
        caller: Caller,
        key: SecretStr | None,
        report: RadioReport,
        deadline: float,
    ) -> HandlerResult:
        """A radio from the item with this ID (``cid``: a catalog item's), answered by the
        ``deadline``. The item's ID in the library (``native``), when it is there and the
        caller can see it: Navidrome's own answer then fills up a short list, and is the
        answer when nothing is known. A library item the caller cannot see gets Navidrome's
        answer, and nothing is asked for it; a catalog item whose library copy it cannot see
        is a catalog item."""

        def left() -> float:
            return max(0.0, deadline - self.clock())

        seed: Seed | None = None
        native: str | None = None
        client = (caller.username, call.client)
        try:
            # (Its catalog lookups take a radio's turn, as a list's do.)
            with anyio.move_on_after(left()):
                async with (await self._slots(catalog)).turn():
                    seed, native = await self._item(call, catalog, cid, ident, report)
        except CatalogError as exc:
            log.info("radio: the catalog item unavailable: %s", exc.reason)
        except _NotTold:  # whether the caller sees the library's copy: as before
            report.list = "the library's copy not told"
            return None
        report.item = native
        if seed is None:
            report.list = "the item not told"
            return None
        report.seen = True
        scope = catalog_scope(catalog)
        store = self.additions.discographies
        await self._token_check()
        base = f"{scope}:radio:{_seed_key(seed)}"
        list_key = base + self._ending(key)
        saved = await store.get_songs(list_key) if store is not None else None
        alone = None  # a list of Last.fm alone, to add ListenBrainz's part to
        if saved is None and store is not None and list_key.endswith(WITH_LISTENBRAINZ):
            saved = alone = await store.get_songs(base)
        # A linked library song's list made from its tags in the library (the catalog did not
        # answer) is saved under its names, never the catalog item's: shown while the
        # catalog's is made again.
        named = f"{scope}:radio:{_seed_key(replace(seed, song=None))}" if seed.song else None
        stand_in = None
        if saved is None and store is not None and named is not None and seed.title:
            stand_in = await store.get_songs(named + self._ending(key))
            if stand_in is None and self._ending(key) == WITH_LISTENBRAINZ:
                stand_in = await store.get_songs(named)

        def enrich(songs: tuple[CatalogTrack, ...]) -> Callable[[Client], Awaitable[None]]:
            if seed.of_song:
                return lambda client: self._enrich_songs(catalog, seed, list_key, songs, client)
            return lambda client: self._enrich_artist(catalog, key, seed, list_key, client)

        built_artist = ""

        async def save(key: str, songs: tuple[CatalogTrack, ...], *, stale: bool = False) -> None:
            assert store is not None
            await store.save_songs(key, songs, stale=stale, seed_artist=built_artist)

        async def make(found: _List[CatalogTrack]) -> None:
            nonlocal built_artist
            if seed.of_song:  # (the catalog's song asked for now: past the guards)
                full = await self._full(catalog, seed)
                built_artist = found.seed_artist = full.artist
                await self._song_list(catalog, key, full, found)
                if seed.song is not None and full.track is None and named is not None:
                    found.kept = False  # (not the catalog item's list)
                    if store is not None and found.so_far():
                        ending = "" if found.waiting else self._ending(key)
                        await save(named + ending, found.so_far())
                    return
            else:
                await self._artist_list(catalog, key, seed, found)
            if found.waiting:
                found.after = enrich(found.so_far())

        known_list = (saved.songs, saved.fresh) if saved is not None else None
        if known_list is None and stand_in is not None:
            known_list = (stand_in.songs, False)  # (the catalog item's is made meanwhile)
        if seed.of_song:
            known = saved or stand_in
            report.picks.seed_artist = fold((known.seed_artist if known else "") or seed.artist)

        def held(head: tuple[CatalogTrack, ...]) -> int:
            return len(_distinct(head, seed.track, seed.isrc, seed.song))

        reserve = min(ENTRY_SECONDS, self.additions.budget / 4)
        songs, report.list = await self._list(
            list_key,
            known_list,
            make,
            save if store is not None else None,
            max(0.0, left() - reserve),
            client,
            "songs",
            enough=(held, count),
            picks=report.picks if seed.of_song else None,
        )
        if alone is not None:
            self._enrich_soon(list_key, enrich(alone.songs), client, "songs")
        # (A list still being made may name a recording twice, or the song itself.)
        songs = _distinct(songs or (), seed.track, seed.isrc, seed.song)
        told: list[tuple[list[dict[str, Any]], int]] = []
        making = self._making.get(list_key) if report.list.startswith("first page") else None
        if making is not None and songs:
            # Answered early: only the songs this caller is shown count - while fewer are,
            # the list's next songs are waited for, as long as the list is waited for.
            making.join()
            try:
                begun = making.begun
                quick = begun is None or self.clock() - begun < PAGE_AFTER
                goal = count if quick else min(count, FIRST_PAGE)

                def settled() -> tuple[CatalogTrack, ...]:
                    """The songs known for good now (as ``_list`` answers them)."""
                    if making.done.is_set() and making.complete:
                        known = making.so_far()
                    else:
                        known = making.head() or (making.so_far() if making.done.is_set() else ())
                    return _distinct(known, seed.track, seed.isrc, seed.song)

                last = False
                while True:
                    checked = songs
                    try:
                        shown = await self._entries(
                            call, checked, count, report.picks, native, left
                        )
                    except (TimeoutError, Unknown):
                        told.clear()  # (told below, as for any answer)
                        break
                    told[:] = [shown]
                    # More may have become known while the caller's songs were told: those
                    # are told too before anything is decided (time allowing).
                    songs = settled()
                    if songs != checked and len(songs) >= len(checked) and left() > reserve:
                        continue
                    songs = checked  # (what was told)
                    if len(shown[0]) >= goal or making.done.is_set() or last:
                        break
                    target = held(checked) + goal - len(shown[0])
                    with anyio.move_on_after(max(0.0, left() - reserve)) as waiting:
                        await making.until(held, target)
                    last = waiting.cancelled_caught
                    songs = settled()
            finally:
                making.leave()
        elif self.varied and _whole(report.list):
            songs = _varied(songs, count, self.additions.twins)
        if not songs:
            report.list += "; the answer from before"
            return None
        theirs_only = [t for t in songs if t.ref.catalog != LIBRARY_SONG]
        if self.additions.artwork is not None:  # their covers need no album request
            self.additions.artwork.tracks(theirs_only)
        remember = getattr(catalog, "remember", None)
        if remember is not None:  # ... and a play no song lookup
            remember(theirs_only)
        failed: list[Exception] = []
        # A list shorter than the count is filled up with Navidrome's own answer: asked
        # while the library's songs are told (a longer one only when it falls short).
        early = native is not None and len(songs) < count
        theirs: list[LibraryAnswer | None] = []
        # (Waited for briefly when the list has a first page of songs to show.)
        fill = OWN_FILL if len(songs) >= FIRST_PAGE else math.inf

        async with anyio.create_task_group() as group:

            async def tell() -> None:
                if told:  # (told already, for these songs)
                    return
                try:
                    told.append(await self._entries(call, songs, count, report.picks, native, left))
                except Exception as exc:
                    failed.append(exc)
                    group.cancel_scope.cancel()

            async def ask() -> None:
                assert native is not None
                report.own_asked = True
                wait = min(left(), fill)
                own, _ = await self._own_answer(call, cid, native, caller.username, wait, report)
                theirs.append(own)

            group.start_soon(tell)
            if early:
                group.start_soon(ask)
        if failed and isinstance(failed[0], (TimeoutError, Unknown)):
            log.info("radio: the library's songs not told (%s)", type(failed[0]).__name__)
            report.list += "; the library's songs not told"
            return None
        if failed:
            raise failed[0]
        added, report.native = told[0]
        report.exposed = [str(e["id"]) for e in added if isinstance(e, dict) and e.get("id")]
        if not added and not report.picks.hidden:  # (nothing to filter)
            return theirs[0].reply(compress=accepts_gzip(call)) if theirs and theirs[0] else None
        element = "similarSongs2" if call.name == "getSimilarSongs2" else "similarSongs"
        if native is not None and len(added) < count:  # Navidrome's own answer fills it up
            if not early:
                report.own_asked = True
                wait = min(left(), fill)
                own, _ = await self._own_answer(call, cid, native, caller.username, wait, report)
                theirs.append(own)
            own = theirs[0] if theirs else None
            filled = await self._filled(call, own, native, element, added, count, report)
            if filled is not None:
                return filled
        report.shown = len(added)
        if not added:
            return empty_answer(call, element, self.server())
        return subsonic_ok(call, {element: {"song": added}}, self.server())

    async def _item(
        self,
        call: RestCall,
        catalog: Catalog,
        cid: CatalogId | None,
        ident: str,
        report: RadioReport,
    ) -> tuple[Seed | None, str | None]:
        """(What a radio of the item with this ID starts from, the item's ID in the library
        when it is there for the caller.)"""
        if cid is None:
            seed, report.what = await self._library_seed(call, catalog, ident)
            return seed, ident
        kind = {"tr": "song", "al": "album", "ar": "artist"}[cid.kind]
        report.what = f"a catalog {kind}"
        # An album's or an artist's (cached) lookup finds its list's key, also while the
        # guards hold: a saved list answers then too.
        known = await self._known_artist(catalog, cid)
        native = await self._mapped(call, cid, known)
        report.what += " in the library" if native else ""
        return await self._seed(catalog, cid, known), native

    async def _navidrome_s(
        self, call: RestCall, cid: CatalogId | None, native: str
    ) -> LibraryAnswer | None:
        """Navidrome's own answer to the request, for the library item's own ID."""
        asked = call
        if cid is not None:  # the item's own ID, as Navidrome knows it
            asked = call.rewritten(lambda k, v: native if k == "id" else None)
        return await raw_library_answer(self.additions.upstream, asked)

    async def _own_answer(
        self,
        call: RestCall,
        cid: CatalogId | None,
        native: str,
        user: str,
        wait: float,
        report: RadioReport,
        *,
        shared: bool = True,
    ) -> tuple[LibraryAnswer | None, bool]:
        """(Navidrome's own answer to the request for the library item, whether it did not
        come within ``wait`` seconds.) One remembered for the caller, the item and the
        request's form is had at once; else it is asked for once for all who wait for it -
        to its end in the background (``OWN_LIMIT`` at most), remembered when it is a
        successful one (``OWN_SECONDS``). None in time: Navidrome cannot be reached. Each
        caller gets its own copy (``_filled`` changes the document it reads). ``shared``
        False - the request did not prove that the caller sees the item -: Navidrome's
        answer now, for this request alone (an item the caller lost gets Navidrome's error,
        never an answer from before)."""
        if not shared:
            with anyio.move_on_after(wait) as waiting:
                return await self._navidrome_s(call, cid, native), False
            return None, waiting.cancelled_caught
        key: _OwnKey = (user, call.name, native, call.fmt, call.get("count") or "")
        kept = self._own_kept.get(key)
        if kept is not None and kept[0] > self.clock():
            self._own_kept.move_to_end(key)
            report.list += "; Navidrome's own answer remembered"
            return _copied(kept[1]), False
        asking = self._own_asking.get(key)
        if asking is None:
            asking = self._own_asking[key] = _OwnAsked()
            run = self._ask_own(key, asking, call, cid, native)
            if self.spawn is not None:
                self.spawn(run)
            else:  # (no background: asked while the request waits)
                with anyio.move_on_after(wait):
                    await run()
        with anyio.move_on_after(wait):
            await asking.done.wait()
        if not asking.came:
            return None, True
        return (_copied(asking.answer) if asking.answer is not None else None), False

    def _ask_own(
        self, key: _OwnKey, asking: _OwnAsked, call: RestCall, cid: CatalogId | None, native: str
    ) -> Callable[[], Coroutine[Any, Any, None]]:
        """The asking of Navidrome's own answer (``_own_answer``): remembered when it is a
        successful one."""

        async def run() -> None:
            try:
                with anyio.move_on_after(OWN_LIMIT):
                    asking.answer = await self._navidrome_s(call, cid, native)
                    asking.came = True
                answer = asking.answer
                if (
                    answer is not None
                    and len(answer.body) <= OWN_BYTES
                    and await _copied(answer).document() is not None  # (no error)
                ):
                    self._remember_own(key, answer)
            finally:
                self._own_asking.pop(key, None)
                asking.done.set()

        return run

    def _remember_own(self, key: _OwnKey, answer: LibraryAnswer) -> None:
        """Navidrome's own answer kept for ``OWN_SECONDS``; the oldest forgotten first while
        those kept hold more than ``OWN_BYTES``."""
        old = self._own_kept.pop(key, None)
        if old is not None:
            self._own_bytes -= len(old[1].body)
        self._own_kept[key] = (self.clock() + OWN_SECONDS, answer)
        self._own_bytes += len(answer.body)
        while self._own_bytes > OWN_BYTES and self._own_kept:
            _, (_, gone) = self._own_kept.popitem(last=False)
            self._own_bytes -= len(gone.body)

    async def _filled(
        self,
        call: RestCall,
        own: LibraryAnswer | None,
        native: str,
        element: str,
        added: list[dict[str, Any]],
        count: int,
        report: RadioReport,
    ) -> Reply | None:
        """Navidrome's own answer for the library item (``own``), with the radio's songs
        first and its own after them - none twice, nor the item itself - up to ``count``.
        None when it adds nothing, or did not answer in time: the radio's songs alone then."""
        found = await own.parsed(element) if own is not None else None
        if own is None or found is None:
            report.list += "; Navidrome's own answer not told"
            return None
        document, listed = found
        held = {native, *(str(entry.get("id")) for entry in added)}
        recordings = {isrc for entry in added for isrc in isrcs(entry)}
        more: list[dict[str, Any]] = []
        for entry in listed.get("song") or ():
            if len(added) + len(more) >= count:
                break
            if not isinstance(entry, dict) or str(entry.get("id")) in held:
                continue
            if recordings & set(isrcs(entry)):
                continue  # a recording the radio has
            if not report.picks.accepts(entry):
                continue
            held.add(str(entry.get("id")))
            recordings.update(isrcs(entry))
            more.append(entry)
        if not more:
            return None
        listed["song"] = [*added, *more]
        report.shown, report.filled = len(added) + len(more), len(more)
        return own.reply(document=document, compress=accepts_gzip(call))

    async def _seed(
        self, catalog: Catalog, cid: CatalogId, known: str | None = None
    ) -> Seed | None:
        """A catalog item's seed. A song's is its reference alone: the catalog's song is asked
        for when its list is made (``_full``), never for a saved one, nor during a sync. An
        artist's name: ``known``, else asked. A compilation's (the catalog's kind of release,
        or no artist of its own): its leading performers."""
        if cid.kind == "tr":
            return Seed("", song=cid.ref)
        if cid.kind == "al":
            release = await catalog.album(cid.ref.id)
            name, ref = await self._first(
                catalog, release.artist, release.artists, release.artist_refs
            )
            if release.kind is ReleaseKind.COMPILATION or not _somebody(name):
                tracks = release.tracks
                performers = _compilation(t.artists[0] if t.artists else t.artist for t in tracks)
                if performers is not None:
                    return performers
            return Seed(name, ref) if _somebody(name) else None
        if known is None:
            known = (await catalog.artist(cid.ref.id)).name
        return Seed(known, cid.ref) if _somebody(known) else None

    async def _known_artist(self, catalog: Catalog, cid: CatalogId) -> str | None:
        """A catalog artist's name when it is known here without asking the catalog: shown
        recently, or saved with its top songs."""
        if cid.kind != "ar":
            return None
        known = self.shown.name_of(cid.ref) if self.shown is not None else None
        store = self.additions.discographies
        if known is None and store is not None:
            known = await store.get_name(f"{catalog_scope(catalog)}:top:who:{cid.ref}")
        return known

    async def _full(self, catalog: Catalog, seed: Seed) -> Seed:
        """A catalog song's seed with the catalog's song and its names (asked for when its list
        is made); a library song Shijhon links to it keeps its names in the library when the
        catalog does not answer. A song that names nobody has a seed of no names (no list)."""
        if seed.song is None or seed.track is not None:
            return seed
        try:
            async with (await self._slots(catalog)).turn():
                track = await catalog.song(seed.song.id)
        except CatalogError as exc:
            if not seed.title:
                raise
            log.info("radio: a library song's catalog song unavailable: %s", exc.reason)
            return seed
        async with (await self._slots(catalog)).turn():  # (its first artist, when asked)
            name, ref = await self._first(catalog, track.artist, track.artists, track.artist_refs)
        if not _somebody(name) or not track.title.strip():
            return seed if seed.title else Seed("", song=seed.song)
        return Seed(name, ref, track, _lead(track.artist), track.title, track.isrc, seed.song)

    async def _mapped(self, call: RestCall, cid: CatalogId, known: str | None = None) -> str | None:
        """The library's item a catalog ID maps to, when the caller can see it (one request,
        as the caller); else None: the catalog's item, with nothing of the library's.
        :class:`_NotTold` when Navidrome does not say (the request then goes on as before).
        An artist whose name is ``known`` is the library artist of that name."""
        if cid.kind == "ar" and known is not None:
            native = (await self._library()).get(fold(known))
        else:
            native = await self.native(cid) if self.native is not None else None
        if native is None:
            return None
        kind = {"tr": "song", "al": "album", "ar": "artist"}[cid.kind]
        seen = await self._native_item(call, _ASKED[kind], native, kind)
        return native if seen is not None else None

    async def _library_seed(
        self, call: RestCall, catalog: Catalog, ident: str
    ) -> tuple[Seed | None, str]:
        """(What a radio from the library item with this ID starts from - None when the caller
        cannot see it, or it names nobody -, what it is, for the log). The caller's own
        request for the item proves it can see it, and gives its names: one request when its
        kind is known (Shijhon's links, the album artists' index, or seen before), else a
        song, an album and an artist asked for in turn. Nothing else is asked first."""
        kind, linked = await self._kind(catalog, ident)
        try:
            if kind is not None:
                entry = await self._native_item(call, _ASKED[kind], ident, kind)
                if entry is None:
                    return None, f"a library {kind} the caller cannot see"
            else:
                for kind in _ASKED:
                    entry = await self._native_item(call, _ASKED[kind], ident, kind)
                    if entry is not None:
                        self._remember_kind(ident, kind)
                        break
                else:
                    return None, "no library item the caller can see"
        except _NotTold:
            return None, "a library item not told"
        if kind == "song":
            credit, title = str(entry.get("artist") or ""), str(entry.get("title") or "")
            name = _first_named(entry) or _lead(credit)
            found = isrcs(entry)
            isrc = found[0] if found else None
            if linked is not None:  # the catalog song's radio
                names = _somebody(name) and bool(title.strip())
                seed = Seed(name, None, None, _lead(credit), title, isrc, linked)
                return (seed if names else Seed("", song=linked)), (
                    "a library song of the catalog's"
                )
            if not _somebody(name) or not title.strip():
                return None, "a library song"
            return Seed(name, None, None, _lead(credit), title, isrc), "a library song"
        name = _first_named(entry) or _lead(str(entry.get("artist") or entry.get("name") or ""))
        if kind == "artist":
            name = str(entry.get("name") or "")
            return (Seed(name) if _somebody(name) else None), "a library artist"
        if entry.get("isCompilation") is True or not _somebody(name):
            songs = [s for s in entry.get("song") or () if isinstance(s, dict)]
            performers = _compilation(
                _first_named(s) or _lead(str(s.get("artist") or "")) for s in songs
            )
            if performers is not None:
                return performers, "a library compilation"
        return (Seed(name) if _somebody(name) else None), "a library album"

    async def _kind(self, catalog: Catalog, ident: str) -> tuple[str | None, CatalogRef | None]:
        """(The kind of the library item with this ID, when it can be told without asking
        Navidrome; the catalog song Shijhon links it to, for a song)."""
        linked = await self._linked(ident)
        if linked is not None and linked.catalog != catalog.key:
            linked = None
        if linked is not None:
            return "song", linked
        if (known := self._kind_of.get(ident)) is not None:
            return known, None
        if ident in (await self._library()).values():
            self._remember_kind(ident, "artist")
            return "artist", None
        return None, None

    def _remember_kind(self, ident: str, kind: str) -> None:
        if len(self._kind_of) >= KINDS_REMEMBERED:
            self._kind_of.clear()
        self._kind_of[ident] = kind

    async def _linked(self, song: str) -> CatalogRef | None:
        """The catalog song Shijhon links a library song to, if any."""
        row = await self.additions.store.fetchone(
            "SELECT track_ref FROM track_links WHERE song_id = ? ORDER BY track_ref LIMIT 1",
            [song],
        )
        if row is None:
            return None
        try:
            return CatalogRef.parse(str(row["track_ref"]))
        except ValueError:
            return None

    async def _native_item(
        self, call: RestCall, method: str, ident: str, key: str
    ) -> dict[str, Any] | None:
        """Navidrome's entry of the item with this ID, asked as the caller (``getSong``,
        ``getAlbum``, ``getArtist``); None when it has none of that kind for the caller."""
        answer = await raw_library_answer(
            self.additions.upstream, as_caller(call, method, [("id", ident)])
        )
        if answer is None or answer.status != 200:
            raise _NotTold
        try:
            response = json.loads(answer.body)["subsonic-response"]
            if response.get("status") == "ok":
                entry = response.get(key)
                return entry if isinstance(entry, dict) else None
            code = response["error"]["code"]
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise _NotTold from exc
        if code == NOT_FOUND:
            return None
        raise _NotTold

    @staticmethod
    async def _first(
        catalog: Catalog, credit: str, names: Sequence[str], refs: Sequence[CatalogRef]
    ) -> tuple[str, CatalogRef | None]:
        """The first artist of a credit, with its catalog item when known: Last.fm knows
        artists one by one, and a credit may name several ("A & B", or a duo of that
        name - only the catalog's artist items tell)."""
        if names:
            return names[0], refs[0] if len(refs) == len(names) else None
        if len(refs) > 1:
            try:
                return (await catalog.artist(refs[0].id)).name, refs[0]
            except CatalogError as exc:
                log.info("radio: a song's first artist unavailable: %s", exc.reason)
        return _lead(credit), refs[0] if len(refs) == 1 else None

    async def _entries(
        self,
        call: RestCall,
        songs: Sequence[CatalogTrack],
        count: int,
        picks: _Picks,
        seed: str | None = None,
        left: Callable[[], float] | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """(The first ``count`` of ``songs`` that can be shown, as entries; how many of them
        are the library's): each as the library has it (its own entry for the caller), else
        as a catalog song (a song only the library has, ``LIBRARY_SONG``, is the library's
        song of its ID); none twice, and never the library's song ``seed`` (the radio's own).
        A song Navidrome does not give the caller takes no place: the list is gone down
        until there are ``count``, or ``left`` (the request's time) ends - then what was
        told by then, :class:`TimeoutError` when nothing was. :class:`Unknown` when Navidrome
        cannot say."""
        library = await self._library()
        # A first page may be told again as more of its songs become known.
        picks.artists.clear()
        picks.excluded.clear()
        held: set[str] = {seed} if seed is not None else set()
        recordings: set[str] = set()
        added: list[dict[str, Any]] = []
        natives = 0
        # Match only as many songs as the answer takes, skipping whole runs by artists
        # already at their limit instead of asking the library about each in turn.
        waiting = (
            t
            for t in merge_twins(songs, self.additions.twins)
            if not picks.artists or not picks.full(_track_lead(t))
        )
        while len(added) < count:
            batch = list(islice(waiting, count - len(added)))
            if not batch:
                break
            told: list[tuple[list[dict[str, Any]], int]] = []
            with anyio.move_on_after(left() if left is not None else math.inf):
                told.append(await self._batch(call, batch, library, held, recordings, picks))
            if not told:
                if added:
                    break  # (the time is up: what was told by then)
                raise TimeoutError
            added += told[0][0]
            natives += told[0][1]
        return added[:count], natives

    async def _batch(
        self,
        call: RestCall,
        batch: Sequence[CatalogTrack],
        library: Mapping[str, str],
        held: set[str],
        recordings: set[str],
        picks: _Picks,
    ) -> tuple[list[dict[str, Any]], int]:
        """``_entries`` of a few songs: (their entries, how many are the library's)."""
        library_songs = self.additions.library_songs
        chosen: list[tuple[CatalogTrack, str | None]] = []
        theirs = [t for t in batch if t.ref.catalog != LIBRARY_SONG]
        # Asked of Navidrome by title only for an artist the library has.
        ours = [t for t in theirs if artist_names(t.artist) & library.keys()]
        songs_of = await library_songs.native(ours, search=True)
        songs_of.update(await library_songs.native(theirs, search=False))
        songs_of.update({t.ref: t.ref.id for t in batch if t.ref.catalog == LIBRARY_SONG})
        # (A placeholder that plays an owned song is that song once more.)
        backing = await library_songs.backing(songs_of.values())
        for track in batch:
            song = songs_of.get(track.ref)
            same = {s for s in (song, backing.get(song or "")) if s}
            isrc = track.isrc.upper() if track.isrc else None
            if same & held or (isrc is not None and isrc in recordings):
                continue  # the same recording again
            held |= same
            if isrc is not None:
                recordings.add(isrc)
            # A catalog song the library has can be hidden under either identity.
            if picks.hidden and (
                same & picks.hidden.songs
                or picks.hidden.hides(
                    song_id(track.ref),
                    album_id(track.album) if track.album else "",
                    (artist_id(ref) for ref in track.artist_refs),
                )
            ):
                picks.excluded.update(same)
                continue
            chosen.append((track, song))
        wanted = [song for _, song in chosen if song is not None]
        entries = await library_songs.entries(call, wanted) if wanted else {}
        added: list[dict[str, Any]] = []
        natives = 0
        for track, song in chosen:
            if song is None:
                given = each([track], lambda t: song_entry(t, library=library), "song")
                added.extend(entry for entry in given if picks.accepts(entry))
            elif song in entries and picks.accepts(entries[song]):
                natives += 1
                added.append(entries[song])
        return added, natives

    # --- similar artists --------------------------------------------------------------------

    async def similar_artists(
        self, call: RestCall, ctx: RequestContext, artist: CatalogArtist
    ) -> list[dict[str, Any]]:
        """The ``similarArtist`` entries of a catalog artist's info (``getArtistInfo``:
        ``Artist`` entries; ``getArtistInfo2``: ``ArtistID3`` entries, as a search shows
        artists); none when nothing is known in time."""
        catalog = self.catalog
        if not self._on() or catalog is None or not _somebody(artist.name):
            return []
        count = _count(call.get("count"), ARTIST_COUNT)
        caller = await ctx.caller()
        if count <= 0 or caller is None:
            return []
        key, asks = await self._choice(caller)
        if not asks:
            return []
        report = RadioReport(call, "a catalog artist's similar artists")
        try:
            with pacing.urgent(_radio()):
                return await self._similar_artists(
                    call, catalog, artist.name, artist.ref, count, caller, key, report
                )
        finally:
            log.info("%s", report)

    async def library_info(self, call: RestCall, ctx: RequestContext) -> HandlerResult:
        """``getArtistInfo(2)`` of a library artist - by its own ID, by an album's or a song's
        (whose artist Navidrome answers for), or by the catalog ID of an artist, an album or
        a song the library has (its native ID asked for): Navidrome's answer, its
        ``similarArtist`` list the artists listed as similar (as for a catalog artist: the
        library's artist of that name as the library's entry, else the catalog's), in their
        order, filled up with Navidrome's own similar artists up to the count. The rest of
        the info stays Navidrome's. Navidrome is asked at once, while the caller's
        credentials are checked; its answer is the proof that the caller can see the item -
        an error goes out as it came (for a catalog ID: the request goes on as before), and
        nothing is looked for or asked. Then the list is looked for,
        within ``INFO_WAIT`` of the start, and never waited for when it is not saved (it is
        made in the background for the page's next view): Navidrome's answer unchanged
        then. None (no work): the request goes on as before."""
        catalog = self.catalog
        if not self._on() or catalog is None:
            return None
        if call.fmt == "jsonp" or call.http_method == "HEAD":
            return None
        ident = call.get("id") or ""
        cid = CatalogId.parse(ident)
        count = _count(call.get("count"), ARTIST_COUNT)
        if count <= 0 or (cid is None and (not ident.strip() or ident.startswith("sh."))):
            return None
        started = self.clock()
        native, asked = ident, call
        if cid is not None:  # an item the library has, by its catalog ID (credentials first)
            if cid.ref.catalog != catalog.key or self.native is None:
                return None
            if await ctx.caller() is None:
                return None
            mapped = await self.native(cid)
            if mapped is None:
                return None
            native = mapped
            asked = call.rewritten(lambda k, v: mapped if k == "id" else None)
        callers: list[tuple[Caller, SecretStr | None]] = []

        async def check() -> None:
            try:
                with anyio.move_on_after(INFO_WAIT):
                    caller = await ctx.caller()  # (before any work of Shijhon's)
                    if caller is None:
                        return  # Navidrome's answer has its own credential error
                    key, asks = await self._choice(caller)
                    if asks:
                        callers.append((caller, key))
            except Exception as exc:  # (no verdict on the credentials too: Navidrome's)
                log.info("%s: credentials not told: %s", call.name, type(exc).__name__)

        async with anyio.create_task_group() as group:
            group.start_soon(check)
            own = await raw_library_answer(self.additions.upstream, asked)
        if own is None:
            return None  # (unreachable: the forward has Navidrome's error)
        element = "artistInfo2" if call.name == "getArtistInfo2" else "artistInfo"
        found = await own.parsed(element)
        if found is None:  # Navidrome has no such artist for the caller
            return own.reply(compress=accepts_gzip(call)) if cid is None else None
        if not callers:
            return own.reply(compress=accepts_gzip(call))
        caller, key = callers[0]
        report = RadioReport(call, "a library artist's similar artists")
        entries: list[dict[str, Any]] = []
        try:
            try:
                with anyio.move_on_after(max(0.0, started + INFO_WAIT - self.clock())):
                    name = await self._artist_named(call, catalog, native)
                    if not _somebody(name):
                        report.list = "not an artist the library names"
                    else:
                        with pacing.urgent(_radio()):
                            entries = await self._similar_artists(
                                call, catalog, name, None, count, caller, key, report
                            )
            except Exception as exc:
                log.info("%s: similar artists not told: %s", call.name, type(exc).__name__)
                entries = []
            if not entries:
                report.shown = report.native = 0
                return own.reply(compress=accepts_gzip(call))
            document, info = found
            theirs = [e for e in info.get("similarArtist") or () if isinstance(e, dict)]
            merged = _merged_artists(entries, theirs, count)
            info["similarArtist"] = merged
            report.shown = len(merged)
            report.filled = len(merged) - min(len(entries), count)
            return own.reply(document=document, compress=accepts_gzip(call))
        finally:
            log.info("%s", report)

    async def _artist_named(self, call: RestCall, catalog: Catalog, ident: str) -> str:
        """The name of the artist whose info Navidrome gave the caller for this ID (asked
        only after it did): a library artist's, else a song's artist or an album's (asked
        of Navidrome as the caller once, then remembered a while)."""
        kind, _ = await self._kind(catalog, ident)
        if kind == "artist":
            return await self.additions._library_name(ident) or ""
        known = self._artist_of.get(ident)
        if known is not None and known[1] > self.clock():
            return known[0]
        try:
            for each_kind in (kind,) if kind is not None else ("song", "album"):
                assert each_kind is not None
                entry = await self._native_item(call, _ASKED[each_kind], ident, each_kind)
                if entry is not None:
                    self._remember_kind(ident, each_kind)
                    name = _artist_of_entry(entry)
                    if len(self._artist_of) >= KINDS_REMEMBERED:
                        self._artist_of.clear()
                    self._artist_of[ident] = (name, self.clock() + NAME_SECONDS)
                    return name
        except _NotTold:
            return ""
        if kind is None:  # an artist the index does not have (a guest on a song)
            name = await self.additions._library_name(ident) or ""
            if name:
                self._remember_kind(ident, "artist")
            return name
        return ""

    async def _similar_artists(
        self,
        call: RestCall,
        catalog: Catalog,
        name: str,
        ref: CatalogRef | None,
        count: int,
        caller: Caller,
        key: SecretStr | None,
        report: RadioReport,
    ) -> list[dict[str, Any]]:
        """The ``similarArtist`` entries of the artist of this name (``ref``: its catalog
        item, when known): the saved list, else what is known of it now."""
        store = self.additions.discographies
        await self._token_check()
        base = _similar_key(catalog, name)
        list_key = base + self._ending(key)
        saved = await store.get_artists(list_key) if store is not None else None
        alone = None  # a list of Last.fm alone, to add ListenBrainz's part to
        if saved is None and store is not None and list_key.endswith(WITH_LISTENBRAINZ):
            saved = alone = await store.get_artists(base)

        def enrich(named: tuple[Named, ...]) -> Callable[[Client], Awaitable[None]]:
            async def work(client: Client) -> None:
                await self._enrich_similar(catalog, name, ref, named, client)

            return work

        async def make(found: _List[Named]) -> None:
            await self._similar_list(catalog, key, name, found, ref)
            if found.waiting:
                found.after = enrich(found.so_far())

        named, report.list = await self._list(
            list_key,
            (saved.artists, saved.fresh) if saved is not None else None,
            make,
            store.save_artists if store is not None else None,
            min(INFO_WAIT, self.additions.budget),
            (caller.username, call.client),
            "artists",
            waits=False,  # an artist's page never waits for them: they are there next time
        )
        if alone is not None:
            self._enrich_soon(
                list_key, enrich(alone.artists), (caller.username, call.client), "artists"
            )
        own = await self._library_entries()
        entries: list[dict[str, Any]] = []
        theirs: list[CatalogArtist] = []
        for other, found in named or ():
            if len(entries) >= count:
                break
            if (native := own.get(fold(other))) is not None:
                entries.append(dict(native))
                report.native += 1
            elif found is not None:
                template = await client_artwork_template(catalog, found.artwork_template)
                shown = replace(found, artwork_template=template)
                added = each([shown], artist_entry, "artist")
                entries += added
                theirs += [found] if added else []
        if self.shown is not None and theirs:  # by name, for getTopSongs
            self.shown.shown(theirs)
        report.shown = len(entries)
        if call.name == "getArtistInfo":
            return [{k: e[k] for k in _ARTIST if k in e} for e in entries]
        return entries

    # --- the lists --------------------------------------------------------------------------

    async def _list[T](
        self,
        key: str,
        saved: tuple[tuple[T, ...], bool] | None,
        make: Callable[[_List[T]], Awaitable[None]],
        save: _Save[T] | None,
        wait: float,
        client: Client,
        kind: str,
        *,
        waits: bool = True,
        enough: tuple[Callable[[tuple[T, ...]], int], int] | None = None,
        picks: _Picks | None = None,
    ) -> tuple[tuple[T, ...] | None, str]:
        """(A saved list at once - refreshed in the background when old; without one, what
        is known of it after ``wait`` seconds, the whole list when it was ready by then -
        or, ``enough`` (how many items the list's beginning holds, the requested count), as
        soon as its beginning holds the count, after ``PAGE_AFTER`` seconds a first page;
        and what happened, for the log). The list is made in the background and saved
        when it is complete; requests for the same list share one making. Nothing is
        made while the client is in a burst, while resting after a failure, or while
        ``BUILDS`` others of its ``kind`` are made: then the saved list as it is, or none.
        ``waits`` False: a list that is not saved is not waited for at all - what is known
        of it now (``wait`` then bounds only the check of the catalog's identity)."""
        items, fresh = saved if saved is not None else (None, False)
        noted = False  # (the client's request for ``key`` counted toward a burst)
        if items is None and key not in self._making:  # nothing to show: guards first
            why = self._held(client, key, kind)
            if why is not None:
                return None, f"skipped: {why}"
            noted = True
        guard = getattr(self.catalog, "validate_identity", None)
        if guard is not None:  # a saved list is the catalog's as it identifies itself now
            started = self.clock()
            unchecked = "saved (identity unchecked)" if items is not None else None
            try:
                with anyio.move_on_after(wait) as checking:
                    await guard()
            except CatalogError as exc:
                if exc.reason == IDENTITY_CHANGED:
                    return None, "failed"
                return items, unchecked or "failed"
            if checking.cancel_called:
                return items, unchecked or "timed out"
            wait = max(0.0, wait - (self.clock() - started))
        if fresh:
            return items, "saved"
        making: _List[T] | None = self._making.get(key)
        joined = making is not None
        if making is None:
            why = self._held(client, key, kind, noted=noted)  # (again after the check)
            if why is not None:
                return items, f"skipped: {why}" + (" (the saved list)" if items is not None else "")
            making = self._making[key] = _List()
            self._kinds[key] = kind
            known = len(items) if items is not None else 0
            run = self._run(key, making, make, save, client, kind, known)
            if self.spawn is not None:
                self.spawn(run)
            elif items is None:  # no background: made while its request waits
                making.join()
                try:
                    with anyio.move_on_after(wait):
                        await run()
                finally:
                    making.leave()
            else:
                self._making.pop(key, None)
                self._kinds.pop(key, None)
        if items is not None:
            return items, "saved (refreshing)"
        if waits:
            making.join()
            try:
                with anyio.move_on_after(wait):
                    if enough is None:
                        await making.done.wait()
                    else:
                        await making.first_page(*enough, self.clock)
            finally:
                making.leave()
        if picks is not None and making.seed_artist:
            picks.seed_artist = fold(making.seed_artist)
        found = making.so_far()
        if making.done.is_set() and making.complete:
            return found, "joined" if joined else "asked"
        if making.done.is_set():  # failed partway: its settled beginning, as at a time out
            found = making.head() or found
            return found, "failed" + (f" ({len(found)} known so far)" if found else "")
        if enough is not None and enough[0](head := making.head()) >= min(enough[1], FIRST_PAGE):
            # (Only the settled beginning: a song still looked up keeps its place.)
            return head, f"first page ({len(head)} known so far)"
        if enough is not None and making.thin_ready() and not making.done.is_set():
            # The sources' few songs, then the artist's own top songs (the beginning of the
            # artist's radio that fills them up, being made).
            shown = (*making.head(), *making.early)
            return shown, f"the sources' {len(making.head())} and the artist's top songs"
        if waits and not making.head() and not found and making.early:
            return making.early, "timed out; the artist's top songs meanwhile"
        if not waits:
            return found, "made in the background" + (
                f" ({len(found)} known so far)" if found else ""
            )
        # The settled beginning (a song still looked up keeps its place), or - while the
        # first song is still looked up - what is known.
        found = making.head() or found
        return found, "timed out" + (f" ({len(found)} known so far)" if found else "")

    def _held(self, client: Client, key: str, kind: str, *, noted: bool = False) -> str | None:
        """Why no list is made now, if so. ``noted``: the client's request for ``key`` was
        counted already (a burst is only looked at)."""
        # (A source failing rests only the lists that need it.)
        resting = max(
            self.resting_until,
            self.listening_resting_until
            if key.endswith(WITHOUT_LASTFM)
            else self.lastfm_resting_until,
        )
        if self.clock() < resting or self.clock() < self.additions.resting_until:
            return "resting after a failure"
        if self.additions._quiet(client):
            return "sync or burst"
        if self.sync is not None and noted:
            return "sync or burst" if self.sync.bursting(client) else None
        if self.sync is not None:
            burst = self.sync.note(client, key)
            if burst is Burst.STARTED:
                log.info(
                    "radio: %s asked for %d different lists that are not saved within %gs"
                    " (a sync?); answering those without asking Last.fm or the catalog",
                    _printable(client[1]) or "a client",
                    self.sync.count(client),
                    self.sync.window,
                )
            if burst is not Burst.NO:
                return "sync or burst"
        if sum(1 for made in self._kinds.values() if made == kind) >= BUILDS:
            return "busy"
        return None

    def _run[T](
        self,
        key: str,
        making: _List[T],
        make: Callable[[_List[T]], Awaitable[None]],
        save: _Save[T] | None,
        client: Client,
        kind: str,
        known: int = 0,
    ) -> Callable[[], Coroutine[Any, Any, None]]:
        """The making of a list: saved when it is complete, never after a failure (what
        was found until then is still shown to the requests that wait for it). One made with
        Last.fm alone while ListenBrainz's part is to come is saved under the plain key, the
        list made with both from an older one forgotten, and that part is added for
        ``client`` in the background. One complete but for lookups the catalog kept turning
        away busy is saved as incomplete (shown at once, made again on a request once it is
        ``STALE_REMAKE_SECONDS`` old), and only when it holds more than the saved list it
        would replace (``known`` items)."""
        store = self.additions.discographies

        async def run() -> None:
            made = False
            try:
                with pacing.urgent(making.urgency):
                    await make(making)
                making.complete = True
                stale = making.skipped > 0
                if stale:
                    log.info(
                        "radio: a list made with %d lookups left out (the catalog busy,"
                        " failing or rate limited);"
                        " %d items, saved to be made again",
                        making.skipped,
                        len(making.so_far()),
                    )
                if save is not None and making.kept and (not stale or len(making.so_far()) > known):
                    if making.waiting:
                        plain = key.removesuffix(WITH_LISTENBRAINZ)
                        await save(plain, making.so_far(), stale=stale)
                        if store is not None:  # (made from the plain list before this one)
                            await store.forget(key)
                    else:
                        await save(key, making.so_far(), stale=stale)
                made = True
            except KeyRefused:
                # No outage and no rest: the caller is treated as one without a key from now on.
                log.info("radio: Last.fm refused the caller's key")
            except SimilarUnavailable:
                log.info("radio: no similarity source answered")
                if key.endswith(WITHOUT_LASTFM):
                    self.listening_resting_until = self.clock() + REST_SECONDS
                else:
                    self.lastfm_resting_until = self.clock() + REST_SECONDS
            except CatalogError as exc:
                log.info("radio: the catalog unavailable: %s", exc.reason)
                if exc.kind in ("unavailable", "rate_limited") and not exc.busy:
                    self._rest(exc)
            except Exception as exc:
                log.warning("radio: a list failed: %s", type(exc).__name__)
            finally:
                self._making.pop(key, None)
                self._kinds.pop(key, None)
                making.done.set()
                making.changed()
            if made and making.waiting and making.after is not None:
                self._enrich_soon(key, making.after, client, kind, noted=True)

        return run

    async def _song_list(
        self, catalog: Catalog, key: SecretStr | None, seed: Seed, found: _List[CatalogTrack]
    ) -> None:
        """A song's radio: the songs listed as similar to it that the catalog or the library
        has, in the lists' order; with few of them, its artist's radio after them. A song
        that names nobody has none."""
        assert self.similarity is not None
        if not seed.title:
            return
        try:
            async with anyio.create_task_group() as group:
                if seed.ref is not None:  # (its artist's catalog item: one request, no search)
                    found.early_pending = True
                    group.start_soon(self._early, catalog, seed, found)
                await self._song_list_of(catalog, key, seed, found)
                group.cancel_scope.cancel()  # (the list is made: not needed any more)
        except ExceptionGroup as failed:  # (the list's own failure, as it was raised)
            if len(failed.exceptions) == 1:
                raise failed.exceptions[0] from None
            raise

    async def _early(self, catalog: Catalog, seed: Seed, found: _List[CatalogTrack]) -> None:
        """The song's artist's own top songs, asked at once: what a request is shown when its
        time is up before any similar song is known - the beginning of the artist's radio
        that fills up a song the sources know little of (ListenBrainz alone, one request a
        second, can take longer than the wait for a song it does not know)."""
        assert seed.ref is not None
        try:
            async with (await self._slots(catalog)).turn():
                songs = await self._top(catalog, CatalogArtist(seed.ref, seed.artist))
            found.early = _distinct(songs[:OWN_SONGS], seed.track, seed.isrc, seed.song)
        except CatalogError as exc:
            log.info("radio: the artist's top songs unavailable: %s", exc.reason)
        finally:
            found.early_pending = False
            found.changed()

    async def _song_list_of(
        self, catalog: Catalog, key: SecretStr | None, seed: Seed, found: _List[CatalogTrack]
    ) -> None:
        assert self.similarity is not None
        listed = await self.similarity.tracks(key, _names(seed), SIMILAR_TRACKS)
        pairs, found.waiting, found.kept = listed.items, listed.waiting, listed.kept
        found.found = [None] * len(pairs)
        found.unresolved = set(range(len(pairs)))
        found.begun = self.clock()

        slots = await self._slots(catalog)
        library = await self._library()  # (one look at the library's artists for the list)
        order = _InOrder(len(pairs))

        async def look_up(at: int) -> None:
            try:
                if len(found.so_far()) < RADIO_SONGS:
                    turn = order.turn(at, slots)
                    found.found[at] = await self._listed(catalog, library, turn, *pairs[at])
            finally:
                order.passed(at)
                found.unresolved.discard(at)
                found.changed()

        found.skipped += await self._lookups(len(pairs), look_up)
        songs = _distinct(found.so_far(), seed.track, seed.isrc)
        found.found = list(songs)
        found.unresolved.clear()
        found.changed()
        if len(songs) < FEW_SONGS and self._limited_now():
            found.skipped += 1  # (the artist's radio when the catalog may be asked again)
        elif len(songs) < FEW_SONGS:
            more: _List[CatalogTrack] = _List()
            store = self.additions.discographies
            saved = None
            if store is not None:
                artist_key = f"{catalog_scope(catalog)}:radio:artist:{fold(seed.artist)}"
                saved = await store.get_songs(artist_key + self._ending(key))
                if saved is None and self._ending(key) == WITH_LISTENBRAINZ:
                    saved = await store.get_songs(artist_key)
            if saved is not None and saved.fresh:
                more.found = list(saved.songs)
            else:  # (one past its age made again, and kept when that fails)
                found.thin = True  # (a request need not wait for it: ``_List.thin``)
                found.changed()
                try:
                    await self._artist_list(catalog, key, Seed(seed.artist, seed.ref), more)
                except CatalogError as exc:
                    if not (_limits(exc) and songs) and saved is None:
                        raise
                    if _limits(exc):  # (the songs found are kept: made again later)
                        self._limited(exc)
                        more.skipped += 1
                    more.found = list(saved.songs) if saved is not None else []
                except SimilarUnavailable:
                    if saved is None:
                        raise
                    more.found = list(saved.songs)
                found.skipped += more.skipped
            songs = _distinct([*songs, *more.so_far()], seed.track, seed.isrc)
            found.found = list(songs)
            found.changed()
        songs = await self._with_artists(catalog, _song_pool(songs, seed.artist))
        found.found = list(songs)

    async def _listed(
        self,
        catalog: Catalog,
        library: Mapping[str, str],
        turn: AbstractAsyncContextManager[None],
        artist: str,
        title: str,
    ) -> CatalogTrack | None:
        """A song a source lists, for an artist the library has looked for there first: the
        library's one song of that artist and title that Shijhon links to a catalog song (a
        placeholder, a song of a matched release) is that catalog recording, and needs no
        search. Else the catalog's recording (a search, in its ``turn``); else the
        library's song of that artist and title (one only the library has keeps its place in
        the list)."""
        query = core_title(title) or title
        searched = await self._library_songs(library, artist, query)
        candidates = [
            song
            for song in searched
            if same_title(song.get("title"), title)
            and same_artist(str(song.get("artist") or ""), artist)
        ]
        # (A full page of the search may leave another song of that title out: which one is
        # meant, the catalog's search says.)
        whole = len(searched) < CANDIDATES
        linked = await self._linked_track(catalog, candidates) if whole else None
        if linked is not None:
            return linked
        async with turn:
            track = await self._song(catalog, artist, title)
        if track is not None:
            if searched:  # (which library song it is: its entry needs no second search)
                self.additions.library_songs.note(track, query, searched)
            return track
        if not candidates:
            return None
        song = candidates[0]
        found = isrcs(song)
        return CatalogTrack(
            CatalogRef(LIBRARY_SONG, str(song["id"])),
            str(song.get("title") or title),
            str(song.get("artist") or artist),
            0,  # (never a clean or explicit twin of a catalog song)
            isrc=found[0] if found else None,
        )

    async def _library_songs(
        self, library: Mapping[str, str], artist: str, query: str
    ) -> list[dict[str, Any]]:
        """The library's songs found by a title, for an artist the library has (as the
        radio's library songs are found): asked of Navidrome as a list is made (so that a
        saved list needs no search), with the other views' requests to Navidrome
        (``LibrarySongs.titled``). None for another artist, or when unavailable."""
        if not artist_names(artist) & library.keys():
            return []
        try:
            async with self._title_searches:
                return await self.additions.library_songs.titled(query, alone=True)
        except NavidromeError as exc:
            log.info("radio: the library's songs not told: %s", type(exc).__name__)
            return []

    async def _linked_track(
        self, catalog: Catalog, candidates: Sequence[dict[str, Any]]
    ) -> CatalogTrack | None:
        """The catalog recording of the library's only song of a title that Shijhon links
        to one of this catalog (a placeholder, a song of a matched release: that recording
        exactly), as the library's entry describes it. None when there is no such song, or
        several songs of that title (which one is meant: the catalog's search says)."""
        if len({str(song["id"]) for song in candidates}) != 1:
            return None
        song = candidates[0]
        ref = await self._linked(str(song["id"]))
        if ref is None or ref.catalog != catalog.key:
            return None
        seconds = song.get("duration")
        found = isrcs(song)
        album = song.get("album")
        return CatalogTrack(
            ref,
            str(song.get("title") or ""),
            str(song.get("artist") or ""),
            seconds * 1000 if isinstance(seconds, int) else 0,
            isrc=found[0] if found else None,
            explicit=song.get("explicitStatus") == "explicit",
            clean=song.get("explicitStatus") == "clean",
            album_title=album if isinstance(album, str) else None,
        )

    async def _slots(self, catalog: Catalog) -> pacing.Turns:
        """The catalog requests of all lists at once: half of what the catalog's own limit
        lets go without waiting (an add-on's request burst, ``pacing``) - the rest is left
        for listeners' plays and searches -, ``MOST_LOOKUPS`` at most, ``LOOKUPS`` for a
        catalog that declares none.
        Turns go by the lists' urgency (a list a request waits for first), then in order;
        the catalog's request rate still paces them."""
        total = LOOKUPS
        declared = getattr(catalog, "requests_at_once", None)
        if declared is not None:
            try:
                limit = await declared()
            except Exception as exc:
                log.info("radio: the catalog's limit not told (%s)", type(exc).__name__)
                limit = None
            if limit:
                total = max(1, min(int(limit) // 2, MOST_LOOKUPS))
        if self._busy_total is not None:
            if self.clock() < self._calm_at:
                total = min(total, self._busy_total)
            else:
                self._busy_total = None
        if self._limit.total != total:
            self._limit.total = total
        return self._limit

    async def _lookups(
        self,
        count: int,
        work: Callable[[int], Awaitable[None]],
        left_out: Callable[[int], None] | None = None,
    ) -> int:
        """A list's catalog lookups (``_each``): fewer at once while the catalog is busy
        (``_slowed``), and none after it said to wait (``_limited``). How many were left
        out."""
        return await _each(count, work, busy=self._slowed, left_out=left_out, limited=self._limited)

    def _limited(self, exc: CatalogError) -> None:
        """The catalog said to wait while a list was being made (a rate limit): the list
        keeps what was found, and no radio asks the catalog until then (``_rest``)."""
        seconds = self._rest(exc)
        log.info(
            "radio: the catalog rate limited (%s); the list keeps what was found, nothing"
            " asked for %.0fs",
            exc.reason,
            seconds,
        )

    def _rest(self, exc: CatalogError) -> float:
        """No list is made for a while after the catalog failed: ``REST_SECONDS``, or as
        long as it said to wait (``RATE_REST`` after a rate limit that names no time). The
        seconds."""
        if exc.retry_after is not None:
            seconds = max(REST_SECONDS, exc.retry_after)
        else:
            seconds = RATE_REST if exc.kind == "rate_limited" else REST_SECONDS
        self.resting_until = max(self.resting_until, self.clock() + seconds)
        return seconds

    def _limited_now(self) -> bool:
        """Whether radio rests from the catalog now (after a failure or a rate limit)."""
        return self.clock() < self.resting_until

    def _slowed(self) -> None:
        """The catalog turned a list's lookup away busy, or failed it for that request: the
        radios' lookups go half as many at once (``SLOWER_AFTER``), until ``BUSY_CALM``
        seconds pass without such an answer."""
        now = self.clock()
        self._calm_at = now + BUSY_CALM
        if now - self._slowed_at < SLOWER_AFTER:
            return
        self._slowed_at = now
        current = min(self._limit.total, self._busy_total or self._limit.total)
        self._busy_total = max(1, current // 2)
        if self._limit.total != self._busy_total:
            self._limit.total = self._busy_total
        log.info("radio: the catalog busy; %d lookups at once for a while", self._busy_total)

    async def _song(self, catalog: Catalog, artist: str, title: str) -> CatalogTrack | None:
        """The catalog's recording of a song Last.fm names, as a search shows it: the
        original among several versions (``playlists/resolve.py``)."""
        term = _term(f"{artist} {title}")
        if not term:
            return None
        try:
            results = await search_only(catalog, term, SEARCH_LIMIT, TRACKS)
        except CatalogError as exc:
            if exc.kind != "not_found":
                raise
            return None
        wanted = {"artist": artist, "title": title, "prefer_original": True, "lenient_credit": True}
        by_id = {song_id(t.ref): t for t in results.songs}
        try:
            chosen = choose(wanted, searched(results.songs, by_release=True))
        except ValueError:  # a song of the answer without an artist or a title
            return None
        track = by_id.get(chosen.id) if chosen is not None else None
        if track is None or track.artist_refs:
            return track
        # Search results name no artist items: those of the search's own artists, by name.
        by_name = {fold(a.name): a.ref for a in results.artists}
        refs = [by_name.get(fold(p)) for p in featured_names(track.artist) or [track.artist]]
        named = tuple(r for r in refs if r is not None) if all(refs) else ()
        return replace(track, artist_refs=named)

    async def _with_artists(
        self, catalog: Catalog, songs: Sequence[CatalogTrack]
    ) -> tuple[CatalogTrack, ...]:
        """The songs with their artist items, asked for those a search did not name (as a
        search's answer asks; without them a song references its artists through itself)."""
        missing = tuple(
            t.ref.id for t in songs if not t.artist_refs and t.ref.catalog != LIBRARY_SONG
        )
        found: dict[str, tuple[CatalogRef, ...]] = {}
        if missing:
            try:
                async with (await self._slots(catalog)).turn():
                    found = await catalog.artists_of(missing, ())
            except CatalogError as exc:
                log.info("radio: artists of the songs unavailable: %s", exc.reason)
        return tuple(
            replace(t, artist_refs=found.get(f"songs:{t.ref.id}", t.artist_refs)) for t in songs
        )

    async def _artist_list(
        self, catalog: Catalog, key: SecretStr | None, seed: Seed, found: _List[CatalogTrack]
    ) -> None:
        """An artist's radio: the artist's top songs in the catalog and those of the
        similar artists, a few of each, in turn - the artist's first, the more similar
        before the less - until there are enough. A compilation's: its leading performers'
        top songs, then those of the artists similar to them (in turn), a few of each. A
        joined name the catalog has no artist of is its names that it has (``_parts``)."""
        performers: list[Named] = []
        for at, name in enumerate([seed.artist, *seed.others]):
            for part in await self._parts(catalog, name, seed.ref if at == 0 else None):
                if all(fold(part[0]) != fold(p[0]) for p in performers):
                    performers.append(part)
        lists_of: list[tuple[Named, ...]] = []
        for name, artist in performers:
            named, waiting = await self._similar_of(
                catalog, key, name, artist.ref if artist is not None else None
            )
            lists_of.append(named)
            found.waiting = found.waiting or waiting
        folded = {fold(name) for name, _ in performers}
        others = [n for n in in_turn(lists_of, lambda n: fold(n[0])) if fold(n[0]) not in folded]
        artists: list[Named] = [*performers, *others]
        firsts = len(performers)
        slots = await self._slots(catalog)
        if found.begun is None:
            found.begun = self.clock()
        # The artists' top songs are asked for together, and taken in the artists' order
        # whatever order they come in: the list is the same whatever the slots. As before,
        # the artists are taken two at a time (``LOOKUPS``) until there are enough songs.
        tops: list[tuple[CatalogTrack, ...] | None] = [None] * len(artists)
        lists: list[tuple[CatalogTrack, ...]] = []
        enough = False

        def take() -> None:
            nonlocal enough
            while not enough and len(lists) < len(artists) and tops[len(lists)] is not None:
                at = len(lists)
                most = OWN_SONGS if firsts == 1 and at == 0 else THEIR_SONGS
                lists.append((tops[at] or ())[:most])
                if len(lists) % LOOKUPS == 0 or len(lists) == len(artists):
                    enough = len(_distinct(_in_turn(lists))) >= RADIO_SONGS
            # What is known for good: each artist's first song, of the artists taken so far
            # (no later artist's song can come before one of them).
            whole = _distinct(_in_turn(lists))[:RADIO_SONGS]
            found.found = list(whole if enough else _distinct([s[0] for s in lists if s]))
            found.changed()

        async def top(at: int) -> None:
            if enough:
                return
            name, artist = artists[at]
            async with slots.turn():
                if enough:
                    return
                if artist is None:  # one the library has: its catalog item, for its songs
                    artist = await self._artist(catalog, name)
                tops[at] = await self._top(catalog, artist) if artist is not None else ()
            take()

        def left_out(at: int) -> None:  # (still busy: the list goes on without its songs)
            tops[at] = ()
            take()

        found.skipped += await self._lookups(len(artists), top, left_out)
        whole: list[CatalogTrack | None] = [*_distinct(_in_turn(lists))[:RADIO_SONGS]]
        found.found = whole

    async def _similar_of(
        self, catalog: Catalog, key: SecretStr | None, name: str, ref: CatalogRef | None
    ) -> tuple[tuple[Named, ...], bool]:
        """(The artists similar to this one - the saved list, else made and saved; one past
        its age made again, and kept when that fails -, whether ListenBrainz's part is still
        to come)."""
        store = self.additions.discographies
        base = _similar_key(catalog, name)
        list_key = base + self._ending(key)
        saved = await store.get_artists(list_key) if store is not None else None
        alone = False
        if saved is None and store is not None and list_key.endswith(WITH_LISTENBRAINZ):
            saved = await store.get_artists(base)  # (ListenBrainz's part is still to come)
            alone = saved is not None
        if saved is not None and saved.fresh:
            return saved.artists, alone
        similar: _List[Named] = _List()
        try:
            await self._similar_list(catalog, key, name, similar, ref)
        except (SimilarUnavailable, CatalogError):
            if saved is None:
                raise
            return saved.artists, alone  # (made again the next time)
        named = similar.so_far()
        if store is not None:
            stale = similar.skipped > 0  # (made again the next time)
            await store.save_artists(base if similar.waiting else list_key, named, stale=stale)
        return named, similar.waiting

    async def _top(self, catalog: Catalog, artist: CatalogArtist) -> tuple[CatalogTrack, ...]:
        """The artist's top songs: the list saved for ``getTopSongs``, else the catalog's."""
        store = self.additions.discographies
        saved = None
        if store is not None:
            saved = await store.get_songs(f"{catalog_scope(catalog)}:top:artist:{artist.ref}")
            if saved is not None and saved.fresh:
                return saved.songs
        try:
            songs = await catalog.top_songs(artist.ref.id, TOP_SONGS)
        except CatalogError as exc:
            if exc.kind == "not_found":
                return ()  # the catalog has no list for this artist
            if saved is None:
                raise
            return saved.songs  # (past its age: the catalog's again the next time)
        return tuple(
            replace(t, artist_refs=(artist.ref,))
            if not t.artist_refs and fold(t.artist) == fold(artist.name)
            else t
            for t in songs
        )

    async def _similar_list(
        self,
        catalog: Catalog,
        key: SecretStr | None,
        name: str,
        found: _List[Named],
        ref: CatalogRef | None = None,
    ) -> None:
        """The artists listed as similar, each with the catalog's artist of that name - not
        asked for an artist the library has: that one is shown as the library's. ``ref``:
        the artist's catalog item, when known (its top songs tell ListenBrainz who it is). A
        joined name the catalog has no artist of: the artists similar to its names that it
        has (``_parts``), in turn, none of those names among them."""
        assert self.similarity is not None
        similarity = self.similarity
        parts = await self._parts(catalog, name, ref)

        async def of(part: str, artist: CatalogArtist | None) -> Listed[str]:
            known = artist.ref if artist is not None else None
            return await similarity.artists(
                key, part, SIMILAR_ARTISTS, lambda: self._titles(catalog, part, known)
            )

        lists = [await of(part, artist) for part, artist in parts]
        names = {fold(part) for part, _ in parts}
        items = [n for n in in_turn([ls.items for ls in lists], fold) if fold(n) not in names]
        found.waiting = any(ls.waiting for ls in lists)
        named, found.skipped = await self._named(catalog, name, items[:SIMILAR_ARTISTS])
        found.found = list(named)

    async def _titles(self, catalog: Catalog, name: str, ref: CatalogRef | None) -> list[str]:
        """A few of the artist's top songs in the catalog (they tell ListenBrainz who it is);
        none when unavailable."""
        try:
            async with (await self._slots(catalog)).turn():  # (as a list's lookups)
                artist = CatalogArtist(ref, name) if ref is not None else None
                artist = artist or await self._artist(catalog, name)
                songs = await self._top(catalog, artist) if artist is not None else ()
        except CatalogError as exc:
            log.info("radio: an artist's top songs unavailable: %s", exc.reason)
            return []
        return [song.title for song in songs[:TITLES]]

    async def _named(
        self, catalog: Catalog, name: str, others: Sequence[str]
    ) -> tuple[tuple[Named, ...], int]:
        """(Each similar artist once (never the artist itself), with the catalog's artist of
        its name - not asked for one the library has: that one is shown as the library's -,
        how many were left out because the catalog stayed busy.)"""
        names: dict[str, str] = {}
        for other in others:
            if _somebody(other) and fold(other) != fold(name):
                names.setdefault(fold(other), other)
        listed = list(names.values())
        library = await self._library()
        found: list[Named | None] = [None] * len(listed)
        slots = await self._slots(catalog)

        async def look_up(at: int) -> None:
            if fold(listed[at]) in library:
                found[at] = (listed[at], None)
                return
            async with slots.turn():
                artist = await self._artist(catalog, listed[at])
            if artist is not None:
                found[at] = (artist.name, artist)

        skipped = await self._lookups(len(listed), look_up)
        return tuple(item for item in found if item is not None), skipped

    # --- ListenBrainz's part, added in the background ---------------------------------------

    def _enrich_soon(
        self,
        key: str,
        work: Callable[[Client], Awaitable[None]],
        client: Client,
        kind: str,
        *,
        noted: bool = False,
    ) -> None:
        """Add ListenBrainz's part to the list saved with Last.fm alone, in the background,
        as background work at the catalog (after the listeners' requests): not while
        ListenBrainz is off or resting (asked again by a later request), while the radio or
        the catalog rests after a failure, while the client is in a sync or a burst (the
        request is counted toward one, unless ``noted``), while the list is made or already
        getting it, or while ``ENRICHMENTS`` others are. The same guards are looked at again
        before the catalog is asked."""
        listening = self.similarity.listening if self.similarity is not None else None
        if listening is None or not listening.available or self.spawn is None:
            return
        if key in self._enriching or key in self._making or len(self._enriching) >= ENRICHMENTS:
            return
        if self._held(client, key, kind, noted=noted) not in (None, "busy"):
            return
        self._enriching.add(key)

        async def run() -> None:
            try:
                with pacing.urgent(pacing.Urgency(pacing.WARM, yields=True)):
                    await work(client)
            except _Postponed as why:
                log.info("radio: ListenBrainz's part postponed: %s", why)
            except ListeningUnavailable:
                log.info("radio: ListenBrainz did not answer; its part is added later")
            except CatalogError as exc:
                log.info("radio: the catalog unavailable: %s", exc.reason)
                if exc.kind in ("unavailable", "rate_limited") and not exc.busy:
                    self._rest(exc)
            except Exception as exc:
                log.warning("radio: adding ListenBrainz's part failed: %s", type(exc).__name__)
            finally:
                self._enriching.discard(key)

        self.spawn(run)

    def _may_ask_catalog(self, client: Client, key: str) -> None:
        """:class:`_Postponed` when the catalog must not be asked for ``client`` now."""
        why = self._held(client, key, "", noted=True)
        if why not in (None, "busy"):
            raise _Postponed(why)

    def _listening_client(self) -> ListenBrainz:
        listening = self.similarity.listening if self.similarity is not None else None
        if listening is None:
            raise ListeningUnavailable
        return listening

    async def _token_check(self) -> None:
        """A ListenBrainz token other than the one the saved lists made with ListenBrainz were
        made with (or none where there was one, or the other way round): those lists are
        forgotten, the radio's and its similar artists', made with both or without Last.fm.
        Looked at once per token in this process; across restarts by a saved mark."""
        listening = self.similarity.listening if self.similarity is not None else None
        store = self.additions.discographies
        if listening is None or store is None:
            return
        token = listening.token_fingerprint() or "none"
        if token == self._token_seen:
            return
        async with self._token_lock:
            if token == self._token_seen:
                return
            if await store.get_name(TOKEN_MARK) != token:
                for ending in (WITH_LISTENBRAINZ, WITHOUT_LASTFM):
                    await store.forget_ending(":radio:", ending)
                await store.save_name(TOKEN_MARK, token)
            self._token_seen = token

    async def _enrich_songs(
        self,
        catalog: Catalog,
        seed: Seed,
        key: str,
        songs: Sequence[CatalogTrack],
        client: Client,
    ) -> None:
        """A song's radio made with Last.fm alone, with ListenBrainz's similar songs that the
        catalog has taken in turn with its own, saved under ``key`` - not when ListenBrainz's
        answer was found while its token was refused or changed (asked again later)."""
        store = self.additions.discographies
        self._may_ask_catalog(client, key)
        seed = await self._full(catalog, seed)
        if not seed.title:
            return
        similar, kept = await self._listening_client().similar_songs_kept(
            _names(seed), SIMILAR_TRACKS
        )
        if not kept:
            raise _Postponed("ListenBrainz's token was refused or changed")
        self._may_ask_catalog(client, key)
        pairs = [(artist, title) for artist, title, _ in similar]
        found: list[CatalogTrack | None] = [None] * len(pairs)
        slots = await self._slots(catalog)
        library = await self._library()
        order = _InOrder(len(pairs))

        async def look_up(at: int) -> None:
            try:
                if sum(1 for t in found if t is not None) < RADIO_SONGS:
                    turn = order.turn(at, slots)
                    found[at] = await self._listed(catalog, library, turn, *pairs[at])
            finally:
                order.passed(at)

        skipped = await self._lookups(len(pairs), look_up)
        theirs = [t for t in found if t is not None]
        merged = _distinct(_in_turn([list(songs), theirs]), seed.track, seed.isrc, seed.song)
        merged = await self._with_artists(catalog, _song_pool(merged, seed.artist))
        if store is not None:
            await store.save_songs(key, merged, stale=skipped > 0, seed_artist=seed.artist)

    async def _enrich_similar(
        self,
        catalog: Catalog,
        name: str,
        ref: CatalogRef | None,
        named: Sequence[Named],
        client: Client,
    ) -> tuple[Named, ...]:
        """An artist's similar artists listed by Last.fm alone, with ListenBrainz's taken in
        turn with them, saved as the list made with both; that list."""
        store = self.additions.discographies
        key = _similar_key(catalog, name) + WITH_LISTENBRAINZ
        self._may_ask_catalog(client, key)  # (the artist's top songs tell who it is)
        others = await self._listening_client().similar_artists(
            name, await self._titles(catalog, name, ref), SIMILAR_ARTISTS
        )
        known = {fold(n) for n, _ in named}
        self._may_ask_catalog(client, key)
        theirs, skipped = await self._named(
            catalog, name, [o for o in others if fold(o) not in known]
        )
        merged = tuple(in_turn([list(named), list(theirs)], lambda n: fold(n[0])))
        merged = merged[: max(SIMILAR_ARTISTS, len(named))]
        if store is not None:
            await store.save_artists(key, merged, stale=skipped > 0)
        return merged

    async def _enrich_artist(
        self,
        catalog: Catalog,
        key: SecretStr | None,
        seed: Seed,
        list_key: str,
        client: Client,
    ) -> None:
        """An artist's radio made with Last.fm alone, made again from its similar artists
        with ListenBrainz's (those added first when missing), saved under ``list_key``."""
        store = self.additions.discographies
        if store is None:
            return
        for at, name in enumerate([seed.artist, *seed.others]):  # (a compilation's each)
            base = _similar_key(catalog, name)
            if await store.get_artists(base + WITH_LISTENBRAINZ) is None:
                alone = await store.get_artists(base)
                ref = seed.ref if at == 0 else None
                named = alone.artists if alone is not None else ()
                await self._enrich_similar(catalog, name, ref, named, client)
        self._may_ask_catalog(client, list_key)
        more: _List[CatalogTrack] = _List()
        await self._artist_list(catalog, key, seed, more)
        if not more.waiting:
            await store.save_songs(list_key, more.so_far(), stale=more.skipped > 0)

    async def _parts(self, catalog: Catalog, name: str, ref: CatalogRef | None) -> list[Named]:
        """The artists a radio takes a name for: the artist itself (``ref``: its catalog
        item, when known). A joined text no catalog artist is named exactly ("Lumen Vale,
        Orrin Pike" that the library keeps as one artist, no catalog having confirmed its
        names): those of its names the catalog has an artist of exactly, in the text's
        order - the sources and the catalog know artists one by one. Only for finding what
        is similar: nothing is written. The name itself when none is found, or the catalog
        does not answer."""
        if ref is not None or not maybe_joined(name):
            return [(name, CatalogArtist(ref, name) if ref is not None else None)]
        try:
            whole = await self._artist(catalog, name)
            if whole is not None:
                return [(name, whole)]
            found: list[Named] = []
            for part in split_names(name) or ():
                if _somebody(part) and (artist := await self._artist(catalog, part)):
                    found.append((artist.name, artist))
        except CatalogError as exc:
            log.info("radio: a joined artist's names not told: %s", exc.reason)
            return [(name, None)]
        return found or [(name, None)]

    async def _artist(self, catalog: Catalog, name: str) -> CatalogArtist | None:
        """The catalog artist of exactly this name: the first one a search for it finds."""
        term = _term(name)
        if not term:
            return None
        try:
            results = await search_only(catalog, term, SEARCH_LIMIT, ARTISTS)
        except CatalogError as exc:
            if exc.kind != "not_found":
                raise
            return None
        return next((a for a in results.artists if fold(a.name) == fold(name)), None)

    # --- the caller, the library ------------------------------------------------------------

    def _on(self) -> bool:
        return self.enabled and self.similarity is not None and self.key_of is not None

    def _listening(self) -> bool:
        """Whether ListenBrainz is asked (it needs no key)."""
        return self.similarity is not None and self.similarity.listening is not None

    def _ending(self, key: SecretStr | None) -> str:
        """The ending of the keys of the lists a caller is shown (see the module)."""
        if key is None:
            return WITHOUT_LASTFM
        return WITH_LISTENBRAINZ if self._listening() else ""

    def _refused(self, key: SecretStr | None) -> bool:
        """Whether Last.fm refused this key lately (its caller is one without a key)."""
        return key is not None and self.similarity is not None and self.similarity.refused(key)

    async def _choice(self, caller: Caller) -> tuple[SecretStr | None, bool]:
        """The caller's Last.fm key (None without one, when that cannot be told, or when
        Last.fm refuses it: then the caller gets what one without a key gets), and whether
        Shijhon makes lists for the caller at all: not for one who chose Navidrome's own
        similar songs, nor for one without a key while ListenBrainz is off."""
        assert self.key_of is not None
        try:
            source, key = await self.key_of(caller.username)
        except Exception as exc:
            log.info("radio: the caller's source not told (%s)", type(exc).__name__)
            source, key = "listenbrainz", None
        if self._refused(key):
            key = None
        return key, source != "navidrome" and (key is not None or self._listening())

    async def _library_entries(self) -> dict[str, dict[str, Any]]:
        """Navidrome's entries of the library's artists by folded name (none when
        unavailable)."""
        if self.additions.library_artists is None:
            return {}
        try:
            return await self.additions.library_artists.entries()
        except Exception as exc:
            log.info("library artists unavailable: %s", type(exc).__name__)
            return {}

    async def _library(self) -> dict[str, str]:
        return {name: str(e["id"]) for name, e in (await self._library_entries()).items()}


type Choice = tuple[str, SecretStr | None]  # (the source of similar songs, a Last.fm key)


class CallerKeys:
    """An account's choice of similar songs on the Playlists page, by the name Navidrome
    accepted its credentials for: its source, and its Last.fm key when that is Last.fm.
    ListenBrainz for an account that chose nothing."""

    def __init__(self, access: AccessService, repository: Repository) -> None:
        self.access = access  # the account's immutable ID: connections belong to it
        self.repository = repository

    async def __call__(self, username: str) -> Choice:
        principal = await self.access.grants(username)
        connection = await self.repository.connection(principal.user_id)
        if connection is None:
            return "listenbrainz", None
        key = connection.lastfm_key if connection.similar_source == "lastfm" else None
        return connection.similar_source, key


# --- helpers ------------------------------------------------------------------------------


def _names(seed: Seed) -> list[tuple[str, str]]:
    """A song as the catalog names it; then without its title's qualifiers ("(feat. X)"),
    and by its first artist alone: a source may know it under either. Last, for a library
    song's joined credit that no catalog artist confirmed ("Lumen Vale, Orrin Pike" kept as
    one artist), by the first name of it: tried only when the others are not known."""
    assert seed.title
    titles = dict.fromkeys((seed.title, core_title(seed.title)))
    credits = dict.fromkeys((seed.credit or seed.artist, seed.artist))
    joined = seed.track is None and seed.ref is None and maybe_joined(seed.artist)
    first = (split_names(seed.artist) or [""])[0] if joined else ""
    if _somebody(first):
        credits.setdefault(first)
    return [(credit, title) for credit in credits for title in titles]


def _seed_key(seed: Seed) -> str:
    """The part of a radio's key that names what it starts from."""
    if seed.song is not None:
        return f"song:{seed.song}"
    if seed.title:  # a library song the catalog is not linked to: by its names
        return f"named:{fold(seed.artist)}:{fold(seed.title)}"
    if seed.others:  # a compilation: its leading performers
        return "artists:" + ":".join(fold(name) for name in (seed.artist, *seed.others))
    return f"artist:{fold(seed.artist)}"


def _compilation(credits: Iterable[str]) -> Seed | None:
    """A compilation's seed: its first ``PERFORMERS`` songs' lead artists, each once, in
    the album's order (none when no song names somebody)."""
    performers: dict[str, str] = {}
    for credit in credits:
        name = _lead(credit)
        if _somebody(name) and len(performers) < PERFORMERS:
            performers.setdefault(fold(name), name)
    names = list(performers.values())
    return Seed(names[0], others=tuple(names[1:])) if names else None


def _first_named(entry: dict[str, Any]) -> str | None:
    """The first of a Navidrome entry's artists (OpenSubsonic's ``artists``), if it names
    them."""
    for artist in entry.get("artists") or ():
        if isinstance(artist, dict) and str(artist.get("name") or "").strip():
            return str(artist["name"]).strip()
    return None


def _merged_artists(
    ours: Sequence[dict[str, Any]], theirs: Sequence[dict[str, Any]], count: int
) -> list[dict[str, Any]]:
    """The similar artists listed (``ours``), then Navidrome's own (``theirs``) that are
    not among them - by ID, or by name -, up to ``count``. An artist of both is shown as
    Navidrome gives it to the caller (its own marks, such as a favorite), in the listed
    place. Navidrome's placeholder IDs for artists not in the library ("-1") are no IDs:
    those entries are told apart by name alone."""
    given = {_real_id(e): e for e in theirs if _real_id(e)}
    merged = [given.get(_real_id(e), e) for e in ours[:count]]
    ids = {_real_id(e) for e in merged} - {""}
    names = {fold(str(e.get("name") or "")) for e in merged} - {""}
    for entry in theirs:
        if len(merged) >= count:
            break
        ident, name = _real_id(entry), fold(str(entry.get("name") or ""))
        if (ident and ident in ids) or (name and name in names):
            continue
        ids.add(ident)
        names.add(name)
        merged.append(entry)
    return merged


def _real_id(entry: dict[str, Any]) -> str:
    """An entry's ID, "" for none or Navidrome's placeholder of an artist it does not have."""
    ident = str(entry.get("id") or "").strip()
    return "" if ident in ("", "-1") else ident


def _artist_of_entry(entry: dict[str, Any]) -> str:
    """The artist of a song's or an album's entry, as Navidrome's artist info takes it: the
    one of its ``artistId``, else the first one it names."""
    wanted = str(entry.get("artistId") or "")
    for artist in entry.get("artists") or ():
        if isinstance(artist, dict) and wanted and str(artist.get("id")) == wanted:
            return str(artist.get("name") or "").strip()
    return _first_named(entry) or _lead(str(entry.get("artist") or ""))


def _lead(credit: str) -> str:
    """A credit without its featured artists: the name Last.fm knows an artist by."""
    return (featured_names(credit) or [credit])[0].strip()


def _somebody(name: str) -> bool:
    """A name that stands for one artist (not "Various Artists")."""
    return bool(fold(name)) and fold(name) not in _NOBODY


def _similar_key(catalog: Catalog, name: str) -> str:
    return f"{catalog_scope(catalog)}:radio:similar:{fold(name)}"


async def _each(
    count: int,
    work: Callable[[int], Awaitable[None]],
    *,
    busy: Callable[[], None] | None = None,
    left_out: Callable[[int], None] | None = None,
    limited: Callable[[CatalogError], None] | None = None,
) -> int:
    """``work`` for each position, begun in order (each takes its turn for the catalog
    itself: ``Radio._slots``). A catalog failure ends the rest and is raised; what was found
    until then stays. Once a position was done (the catalog answers), not so:

    - a position the catalog failed only for that request (``CatalogError.transient``: no
      answer in time, the add-on's error) - left out at once, never asked again (an add-on
      failing under load is not asked more);
    - a rate limit (``_limits``): the positions still to do are left out, the others kept,
      and it is told to ``limited``.

    A position the catalog turned away busy (``CatalogError.busy``) is done again once the
    others are, for ``LATER_SECONDS`` at most together, and left out when still busy then.
    Each busy or failed answer is told to ``busy``; each position left out to ``left_out``.
    How many were left out."""
    failed: list[CatalogError] = []
    stopped: list[CatalogError] = []
    later: list[int] = []
    missing: set[int] = set()
    done: set[int] = set()

    async def each(positions: Iterable[int], again: bool) -> None:
        async with anyio.create_task_group() as group:

            async def one(at: int) -> None:
                while True:
                    try:
                        await work(at)
                        done.add(at)
                        return
                    except CatalogError as exc:
                        if done and _limits(exc):
                            stopped.append(exc)
                            group.cancel_scope.cancel()
                            return
                        if done and exc.transient and exc.kind == "unavailable":
                            missing.add(at)
                        elif not exc.busy:
                            failed.append(exc)
                            group.cancel_scope.cancel()
                            return
                    if busy is not None:
                        busy()
                    if at in missing:
                        return
                    if not again:
                        later.append(at)
                        return
                    await anyio.sleep(LATER_PAUSE)

            for at in positions:
                group.start_soon(one, at)

    await each(range(count), False)
    if not failed and not stopped and later:
        with anyio.move_on_after(LATER_SECONDS):
            await each(sorted(later), True)
    if failed:
        raise failed[0]
    if stopped and limited is not None:
        limited(stopped[0])
    left = [
        at for at in range(count) if at not in done and (stopped or at in missing or at in later)
    ]
    for at in left:
        if left_out is not None:
            left_out(at)
    return len(left)


def _limits(exc: CatalogError) -> bool:
    """Whether the catalog said to wait: a rate limit, or a "not ready yet" that names a time
    longer than busy (``CatalogError.retry_after``)."""
    return exc.kind == "rate_limited" or (
        exc.kind == "unavailable" and exc.retry_after is not None and not exc.busy
    )


def _radio() -> pacing.Urgency:
    """The urgency of a radio's own add-on requests in a client's request: after the client's
    other requests, and leaving half the add-on's burst to them."""
    return pacing.Urgency(pacing.RADIO, yields=True)


def _whole(status: str) -> bool:
    """Whether a list's status (``Radio._list``) says the songs are a whole list: saved, or
    made while the request waited."""
    return status.startswith("saved") or status in ("asked", "joined") or "saved list" in status


def _varied(songs: Sequence[CatalogTrack], count: int, twins: Twins) -> tuple[CatalogTrack, ...]:
    """A whole list for a request of ``count`` songs: its top (``VARIED_TOP``, or twice the
    count) in a random order, then the rest in order - the songs a request is shown are
    taken from the front, so its picks are random songs of the top, and a song the caller
    is not shown makes room for the next one. Clean and explicit twins are one song first,
    as the list's order has them: the same songs as without the picks."""
    songs = merge_twins(songs, twins)
    top = min(len(songs), max(VARIED_TOP, 2 * count))
    picked = list(songs[:top])
    random.shuffle(picked)
    return (*picked, *songs[top:])


def _distinct(
    songs: Sequence[CatalogTrack],
    seed: CatalogTrack | None = None,
    isrc: str | None = None,
    ref: CatalogRef | None = None,
) -> tuple[CatalogTrack, ...]:
    """Each song and each recording (by its ISRC) once, in order; never the seed itself
    (a catalog song, ``ref``, or a recording: ``isrc``)."""
    seen = {seed.ref} if seed is not None else set()
    if ref is not None:
        seen.add(ref)
    recordings = {seed.isrc.upper()} if seed is not None and seed.isrc else set()
    if isrc:
        recordings.add(isrc.upper())
    kept: list[CatalogTrack] = []
    for song in songs:
        isrc = song.isrc.upper() if song.isrc else None
        if song.ref in seen or (isrc is not None and isrc in recordings):
            continue
        seen.add(song.ref)
        if isrc is not None:
            recordings.add(isrc)
        kept.append(song)
    return tuple(kept)


def _in_turn[T](lists: Sequence[Sequence[T]]) -> list[T]:
    """The lists' items in turn: each list's first, then each one's second..."""
    longest = max((len(items) for items in lists), default=0)
    return [items[at] for at in range(longest) for items in lists if at < len(items)]

"""Completing partially owned albums: an owned album that a catalog release completes is
shown complete in apps, and the missing tracks are added to the library - as placeholders
tagged from an owned file, so that they join the album - only when someone uses one of
them. One album, whose owned tracks stay as they are.

**Shown complete, added when used**: an owned album a matched release completes is shown
complete (``deferred``, with the release as its plan): its missing tracks as catalog songs
(``views/complete.py``, from ``view``). It is filled - its missing tracks added - on the
first action on it or on one of those songs (``first_use``, ``fill_album``: a play's
report, a star, a rating, a playlist, the saved queue's current song, a download...), and
by nothing else: views, searches, artist pages, syncs and the paced background check over
the whole library (``library_pass.py``) only match. A saved match answers a view at once,
also while the catalog rests; an album never matched is matched on its view, waiting up
to a budget (the match then goes on in the background); a client viewing many
never-matched albums in a short time (a sync) gets the library's answers for those,
which are queued for background matching instead.

Priorities: albums a search result or an artist page shows are matched in the background,
one at a time with a pause in between, ahead of the background check, which waits for
them; a client whose pages show many albums in a short time gets no more of them queued
for a while.

Each album's outcome is kept per catalog and region in ``album_matches``: ``deferred``
(shown complete, nothing added yet), ``filled`` (its missing tracks added), ``complete``
(nothing to add), ``none`` (not completed: no release fits), ``failed`` (tried again
later, waiting twice as long each time), ``review`` (needs a look: completing it would
mix two albums, or Navidrome kept the added songs apart) or ``kept`` (an administrator
chose not to complete it). Only negative matches expire: after a matcher revision,
changed owned metadata, or seven days. Fresh negatives never query the catalog again. A
plan is followed without asking the catalog again, unless the owned songs changed (their
IDs, positions, titles, lengths or totals). Albums that are catalog releases, and albums
already filled, are left alone - also after a switch to another catalog, whose matches
are kept apart (the scope): filled albums are reused, never refilled. A release already in
the library as another album needs a look.

When several releases fit an album equally well, or the one that fits numbers its tracks
differently from the owned files, the most likely one is picked (``matching/matcher.py``)
and recorded as picked (``picked``: why several could fit). Its tracks keep the release's
numbering, also where an owned song has the same disc and number.

**Until a song is used, the edition can change** (``change_edition``) or the album can be
left with its own songs (``dont_complete``): while nothing is added, only the album's
match changes. Once songs were added, they are taken out first as the cleanup takes a
release out - only when nobody has used any of them, by its rule and its checks, under
its locks; without the cleanup's record of it, so its old IDs never bring it back. A
filled album anyone has used stays as it is, whole. The same transaction writes the
album's new match - for an edition change the chosen release as its plan, with the
album's parts and their owned recordings as that release has them - and retires the old
songs' IDs (``replacements.py``): a use of one that reaches Shijhon waits for the removal,
and afterwards goes on only where a song has that ID again. Nothing of the chosen release
is written ahead of use: its songs are added on the album's next use, as any album shown
complete. Records of releases the cleanup took out of the album before are retired the
same way (but the chosen release's own). A replacement left unfinished by an earlier
version, which filled the album at once, is still finished by Shijhon itself at its next
start, and a few times after a failure (``finish_change``); when that keeps failing, the
album is filled on its next use.

**Never two albums of one name**: a catalog release first used while an owned album of
its name is the same album (``matching/albums.py``) but has a recording the release does
not - so no fill - adds the release's songs that album lacks into it, at the release's
numbers, instead of an album beside it (``first_use``); an album of the release's very
name that is complete takes a bigger edition's other songs the same way on their first use
(nothing else pads a complete album); where that album cannot take them, the use is
refused. The catalog's albums of the name of an album that is completed, complete or left
with its own songs by an administrator are not shown beside it (``unsettled``).

**One release, one album**: owned files of one release can form several albums (a
song tagged "Album", five tagged "Album (Remastered)"). When a release fills an
album, the other owned albums of the same artist and title (edition words aside) whose
songs are all on it are its parts: the album with the closest title, then the most owned
songs, gets the fill - whatever order they are matched in - and the release's tracks owned
in the parts play the owned files there (owned-recording backing); the parts are recorded
as such ("part of …").

**Whose addition it is**: songs added to complete an owned album on its first use are the
installation's own additions, never counted against the daily limit of the account whose
use it was (``placeholders/daily_cap.py``).
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Iterator
from contextlib import AsyncExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import aiosqlite
import anyio
import mutagen

from shijhon.catalog.base import CatalogError
from shijhon.catalog.model import (
    CREDIT_FIELDS,
    CatalogRef,
    CatalogRelease,
    CatalogTrack,
    artwork_url,
    release_data,
    release_from_data,
)
from shijhon.delivery.addon import NEEDS_SIGN_IN
from shijhon.fill.refresh import Refresh
from shijhon.fill.repair import inspect_album
from shijhon.fill.replacements import Replacements
from shijhon.locks import KeyedLocks
from shijhon.matching import covers
from shijhon.matching.albums import Album, Song, pairs, same_album, same_name
from shijhon.matching.grouping import DEFAULT_RULE, AlbumRule
from shijhon.matching.matcher import (
    INCOMPLETE,
    MATCH_REVISION,
    Match,
    Matcher,
    Outcome,
    OwnedAlbum,
    OwnedSong,
    clashes,
    complete_by_tags,
    confirm,
    displaced,
    doubled,
    editions_agree,
    owned_fingerprint,
    recording_on,
    unfit,
)
from shijhon.matching.normalize import core_title, credit_names, fold, same_artist, title_key
from shijhon.navidrome.client import NavidromeError, NavidromeService
from shijhon.navidrome.usage import NotFresh
from shijhon.placeholders.daily_cap import DailyLimitReached, adding_for
from shijhon.placeholders.engine import (
    ApprovalRefused,
    MaterializeError,
    PlaceholderEngine,
    Removal,
    Repair,
    Statements,
)
from shijhon.store import Store
from shijhon.views.bursts import Burst, Bursts, Client

log = logging.getLogger(__name__)
Spawn = Callable[[Callable[[], Coroutine[Any, Any, None]]], None]
MAX_QUEUED = 200  # exposed albums waiting for a match
PER_ANSWER = 5  # albums of one search result or artist page queued
MAX_RETRY = 30 * 86400.0  # the longest wait before a failed album is tried again
IDLE_POLL = 0.5  # seconds: how often the background check asks whether it is its turn
IN_LIBRARY = "the release is in the library as another album"  # needs a look
# Navidrome kept the added songs apart from the album (its scan made them an album of their
# own, or put them into another): the write was undone, and the album needs a look.
SPLIT = "the added songs did not join the album"
# (The engine's words for it: ``PlaceholderEngine._verify_new``.)
_SPLIT_WORDS = (
    "the album split",
    "the placeholders joined another album",
    "the placeholders were split across several albums",
)
CHANGED = "chosen in place of the release it was shown with"
# A completed album whose own files no longer fit the songs added to it: a song of its own
# they were matched with is gone from it. It needs a look; the added songs stay as they are.
FILES_CHANGED = "its own files changed after songs were added to it"
FILES_KEPT = "keep this album as it is with missing originals"
NOT_COMPLETED = "an administrator chose not to complete it"
# Another owned album of the group has a settled match: this one was not matched with it.
GROUP_SETTLED = "another owned album in this group has a settled match"
# Takes one fill out now if nobody uses it (``Cleanup.take_out_now``): the release, and
# statements for the removal's transaction.
TakeOut = Callable[[str, Statements], Awaitable[Removal]]
# Takes one stand-in out now (``Cleanup.take_out_stand_in``): the placeholder, the owned
# song of its track now in the album, statements for the removal's transaction.
StandInOut = Callable[[str, str, Statements], Awaitable[Removal]]
# A filled album whose stand-in stayed (in use, or not decided) is looked at again after this.
STAND_IN_RETRY = 86400.0
# A first use's fill of the same album that has an owned recording the release does not.
JOINED = "the same album: the release's other songs added beside the owned ones"
COVER_SIZE = 600  # the catalog cover asked for when two albums' covers are compared
_COVER_NAMES = ("cover", "folder", "front")  # Navidrome's default cover art priority
_PICTURE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp", ".gif")
SHOWN_PLANS = 20_000  # plans kept read for album lists (a few hundred bytes each)
ANY_SHOWN_SECONDS = 10.0  # how long "no album is shown complete" is believed
NEGATIVE_SECONDS = 7 * 86400.0
LOOKUP_LIMIT = 20_000  # albums the owned-album lookup reads at most, all searches (more: refused)
LOOKUP_NAMES = 8  # credited names it searches at most (more: refused)
_OUTCOMES = {
    Outcome.FILL: "filled",
    Outcome.COMPLETE: "complete",
    Outcome.RETRY: "failed",
    Outcome.NONE: "none",
}


@dataclass(frozen=True)
class Shown:
    """An owned album shown complete before its fill, as its list entries count it:
    the ``owned`` songs its plan links (Navidrome's song count while the plan fits), the
    lengths (ms) of the release's ``missing`` tracks, which its view adds, and the IDs of
    the owned ``songs`` (a selected library list checks the album's own songs by them)."""

    owned: int
    missing: tuple[int, ...]
    songs: frozenset[str] = frozenset()


class ChoiceRefused(Exception):
    """An administrator's action, or a use, cannot be carried out for the album; ``reason``."""

    def __init__(self, reason: str, *, category: str = "owned_fill") -> None:
        super().__init__(reason)
        self.reason = reason
        self.category = category


class Changed(ChoiceRefused):
    """The album's match is no longer the one the administrator was shown when the action
    was chosen (``match_state``): nothing was done."""

    def __init__(self) -> None:
        super().__init__("its match has changed since the page was loaded")


class Unauthorized(ChoiceRefused):
    """Whoever asked for the action may no longer have it carried out
    (``Fills.guard_decisions``): no decision was deleted or recorded since."""


def match_state(row: Any, filled: bool) -> str:
    """A fingerprint of an album's match as a page shows it and its actions depend on it:
    its outcome, release, reason, listed releases and pick, and whether the album is
    filled. An action chosen from a page names the state it saw, and is carried out only
    while the match is still in it (``Fills._expect``)."""
    shown = [
        str(row["outcome"]),
        str(row["release_ref"] or ""),
        str(row["reason"] or ""),
        str(row["candidates"] or ""),
        str(row["picked"] or ""),
        filled,
    ]
    return hashlib.sha256(json.dumps(shown).encode()).hexdigest()[:20]


class InUse(ChoiceRefused):
    """A filled album keeps its release: someone has used a song added to it (``uses``:
    the cleanup's reasons). Nothing was changed."""

    def __init__(self, uses: list[str]) -> None:
        super().__init__("songs added to it are in use: " + ", ".join(uses))
        self.uses = uses


@dataclass
class Decision:
    """What happens to one album: from a match, or from its plan. ``outcome`` is
    ``filled`` (a release fills it), ``deferred`` (it is shown complete with it, nothing
    added), ``complete``, ``review``, ``none``, ``failed`` or ``kept``."""

    outcome: str
    reason: str
    release: CatalogRelease | None = None
    links: dict[CatalogRef, str] = field(default_factory=dict)  # catalog track -> owned song
    candidates: list[str] = field(default_factory=list)
    release_ref: str | None = None
    # Tracks owned in other albums of the release (its parts): they play those files.
    backing: dict[CatalogRef, str] = field(default_factory=dict)
    parts: list[OwnedAlbum] = field(default_factory=list)
    picked: str = ""  # why several releases could fit, when one was picked ("": not picked)
    # A track the fill adds may take a disc and number an owned song of the album has: a
    # picked release keeps its numbering, and a fill taken out is added back as it was.
    shares: bool = False
    removed: int = 0  # songs of the release it was filled from that were taken out first

    @classmethod
    def of(cls, match: Match) -> Decision:
        outcome = _OUTCOMES[match.outcome]
        if match.unfilled:  # (the most likely release, which cannot complete it: not kept)
            return cls(outcome, match.reason, None, {}, match.candidates, None)
        ref = str(match.release.ref) if match.release is not None else None
        decision = cls(
            outcome, match.reason, match.release, dict(match.links), match.candidates, ref
        )
        decision.picked = match.picked
        decision.shares = bool(match.picked)
        return decision

    @property
    def added(self) -> int:
        """Placeholders a fill creates."""
        return len(self.release.tracks) - len(self.links) if self.release is not None else 0

    @property
    def tracks(self) -> int:
        return len(self.release.tracks) if self.release is not None else 0

    @property
    def owned(self) -> int:
        """The release's tracks the owner has: in the album and in its parts."""
        return len(self.links) + len(self.backing)

    @property
    def owned_text(self) -> str:
        """The owned tracks as log lines and reasons count them: "5 owned + 1 from another
        album, of 17" (a part's song is owned, but not in this album)."""
        text = f"{len(self.links)} owned"
        if self.backing:
            others = "another album" if len(self.backing) == 1 else "other albums"
            text += f" + {len(self.backing)} from {others}"
        return f"{text}, of {self.tracks}"


class Fills:
    def __init__(
        self,
        store: Store,
        navidrome: NavidromeService,
        engine: PlaceholderEngine,
        matcher: Matcher,
        *,
        scope: str,
        budget_seconds: float = 3.0,
        retry_seconds: float = 3600.0,
        spawn: Spawn | None = None,
        syncs: Bursts | None = None,
        exposures: Bursts | None = None,
        pause_seconds: float = 5.0,
        rest_seconds: float = 60.0,
        clock: Callable[[], float] = time.time,
        negative_seconds: float = NEGATIVE_SECONDS,
        replacements: Replacements | None = None,
    ) -> None:
        self.store = store
        self.navidrome = navidrome
        self.engine = engine
        # The record of albums filled from another release, which it finishes through
        # ``finish_change`` (the application's own, so that requests look IDs up in it).
        self.replacements = replacements or Replacements(store, engine, navidrome, clock=clock)
        self.replacements.finish = self.finish_change
        self.matcher = matcher
        self.scope = scope  # catalog and region the matches belong to
        # Who an administrator's action is carried out for, asked again before each decision
        # (``guard_decisions``): the task's own, as the engine's write guards are.
        self._decision_guards: ContextVar[tuple[Callable[[], Awaitable[None]], ...]] = ContextVar(
            "album_decision_guards", default=()
        )
        self.budget = budget_seconds
        self.retry_seconds = retry_seconds
        self.spawn = spawn
        self.clock = clock
        self.negative_seconds = negative_seconds
        self.syncs = syncs  # clients opening many unmatched albums: syncing
        self.exposures = exposures or Bursts(20, 60.0)  # clients shown many albums
        self.pause = pause_seconds  # between background matches (about 1 request/s)
        self.rest_seconds = rest_seconds
        self.resting_until = 0.0  # after the catalog failed
        self._rest_noted = 0.0  # the rest a view's log line named
        self._locks = KeyedLocks()
        self._running: dict[str, anyio.Event] = {}
        self._queue: list[str] = []
        self._queued: set[str] = set()
        self._working = False
        self._any_shown: tuple[float, bool] | None = None  # (checked at, any album shown)
        # The plans of albums shown complete in lists, by row: the most recently listed kept.
        self._shown_plans: OrderedDict[tuple[str, float], Shown | None] = OrderedDict()
        self.lookup_limit = LOOKUP_LIMIT
        # Albums found complete that the background check may read from Navidrome again in
        # this run, to see whether their songs changed (``_complete_stale``): set by each
        # run, so that a library of many complete albums is looked at over many runs.
        self.complete_reads = 0
        self.fills = 0  # observable in tests
        # Takes out a stand-in of a track the owner now has in its album (None: they stay).
        self.stand_ins_out: StandInOut | None = None
        # Filled albums looked at for stand-ins: album -> (its songs then, when, whether
        # nothing stayed that may go later).
        self._stand_ins: dict[str, tuple[int, float, bool]] = {}

    # --- views and first use ------------------------------------------------------

    async def viewable(self, album_id: str) -> bool:
        """Whether a view of this album may have something to add (no work, one or two
        small queries): not a catalog album, not filled, and a plan that fills it (checked
        against the owned songs then), no match yet, a negative that may be stale, or a
        failure whose wait is over. No native I/O before authentication."""
        if not album_id or "." in album_id or await self._filled(album_id):
            return False
        row = await self._row(album_id)
        return row is None or _has_plan(row) or row["outcome"] == "none" or self._retry_due(row)

    async def view(self, album_id: str, client: Client) -> tuple[Decision | None, str | None]:
        """(What to show the owned album complete with, why not): the release whose missing
        tracks are shown as catalog songs, or None - Navidrome's answer as it is - with
        the reason worth a log line, if any. Never fills. The caller checked the
        credentials."""
        row = await self._row(album_id)
        if row is not None and _has_plan(row):
            decision = await self._shown(album_id)
            if decision is not None or not await self._candidate(album_id, mind_rest=False):
                return decision, None
        if not await self._candidate(album_id):
            if self.resting and self._rest_noted != self.resting_until:
                self._rest_noted = self.resting_until  # one line a rest
                return None, "the catalog is resting after failing"
            return None, None
        if self.syncs is not None:
            burst = self.syncs.note(client, album_id)
            if burst is Burst.STARTED:
                log.info(
                    "albums: %s viewed %d never-matched albums within %gs (a sync?);"
                    " matching those in the background",
                    _printable(client[1]) or "a client",
                    self.syncs.count(client),
                    self.syncs.window,
                )
            if burst is not Burst.NO:
                self._enqueue([album_id])
                return None, None  # logged once per sync
        if self.spawn is None:  # no background: the answer waits for the whole match
            await self.fill(album_id)
        else:
            done = self._start(album_id)
            with anyio.move_on_after(self.budget):
                await done.wait()
            if not done.is_set():
                return None, f"no match within {self.budget:g}s (the match goes on)"
        decision = await self._shown(album_id)
        if decision is None:
            failed = await self._row(album_id)
            if failed is not None and failed["outcome"] == "failed":
                return None, f"the match failed ({failed['reason']})"
        return decision, None

    async def _shown(self, album_id: str) -> Decision | None:
        """The album's saved plan, when it still fits the owned songs and a release fills
        it."""
        row = await self._row(album_id)
        if row is None or not _has_plan(row):
            return None
        owned = await self._owned(album_id)
        if owned is None:
            return None
        decision = await self._planned(album_id, owned)
        if decision is None or decision.outcome != "filled" or decision.release is None:
            return None
        return decision

    async def planned_release(self, album_id: str) -> CatalogRelease | None:
        """The release an album is shown complete with, by its saved plan - only while
        that plan still fits the owned songs (the artist lists' album pass takes its
        album artists)."""
        decision = await self._shown(album_id)
        return decision.release if decision is not None else None

    async def owner(self, release_ref: str) -> str | None:
        """The owned album a matched release is shown with and not filled yet - also
        when its fill failed (the plan is kept): the release's songs never become a second,
        catalog copy of it."""
        rows = await self.store.fetchall(
            "SELECT album_id, outcome, plan FROM album_matches"
            " WHERE scope = ? AND release_ref = ? AND plan IS NOT NULL",
            [self.scope, release_ref],
        )
        for row in rows:
            owns = _has_plan(row) or row["outcome"] == "failed"
            if owns and not await self._filled(str(row["album_id"])):
                return str(row["album_id"])
        return None

    async def exact(self, release_ref: str) -> str | None:
        """The owned album a match found to have every song of this exact release
        (``complete``): its catalog album is that owned album (its ID opens it, its use
        adds nothing). One small query."""
        row = await self.store.fetchone(
            "SELECT album_id FROM album_matches WHERE scope = ? AND release_ref = ?"
            " AND outcome = 'complete' ORDER BY album_id LIMIT 1",
            [self.scope, release_ref],
        )
        return str(row["album_id"]) if row is not None else None

    async def opened_by(self, release_ref: str) -> str | None:
        """The owned album a catalog album's ID opens: the one it is shown with before its
        fill (``owner``), else the one that has every song of it (``exact``)."""
        return await self.owner(release_ref) or await self.exact(release_ref)

    async def exact_song(self, release_ref: str, track: CatalogRef) -> str | None:
        """The owned song a track of a release ``exact`` names is, as ``first_use`` links
        them (None: no such album, or its songs no longer are every track of the
        release). Asks the catalog for the release (usually cached) only when there is
        such an album."""
        album_id = await self.exact(release_ref)
        if album_id is None:
            return None
        try:
            ref = CatalogRef.parse(release_ref)
            release = await self.matcher.catalog.album(ref.id)
        except (ValueError, CatalogError):
            return None
        if ref.catalog != self.matcher.catalog.key:
            return None
        owned = await self._owned(album_id)
        links = _every_track(owned, release) if owned is not None else None
        return links.get(track) if links is not None else None

    async def pending(self, album_id: str) -> bool:
        """Whether an owned album is shown complete but not filled yet (no work)."""
        if not album_id or "." in album_id:
            return False
        row = await self._row(album_id)
        return row is not None and _has_plan(row) and not await self._filled(album_id)

    def any_shown_known(self) -> bool | None:
        """``any_shown`` as it is kept, without asking the database: None when it is not
        known now (never asked, out of date or forgotten after a match)."""
        kept = self._any_shown
        if kept is None or self.clock() - kept[0] > ANY_SHOWN_SECONDS:
            return None
        return kept[1]

    async def any_shown(self) -> bool:
        """Whether any owned album may be shown complete (a list has nothing to count
        otherwise): one small query, reused a few seconds and redone after a match."""
        now = self.clock()
        if self._any_shown is None or now - self._any_shown[0] > ANY_SHOWN_SECONDS:
            row = await self.store.fetchone(
                "SELECT 1 FROM album_matches WHERE scope = ? AND plan IS NOT NULL"
                " AND outcome = 'deferred' LIMIT 1",
                [self.scope],
            )
            self._any_shown = (now, row is not None)
        return self._any_shown[1]

    async def shown(self, album_ids: Iterable[str]) -> dict[str, Shown]:
        """The owned albums among ``album_ids`` shown complete and not filled yet, for
        album lists: one small query per 500 albums, and their plans read once (kept by row).
        The plan is not checked against the owned songs (that needs Navidrome): the caller
        compares counts."""
        wanted = sorted({a for a in album_ids if a and "." not in a})
        found: dict[str, Shown] = {}
        for start in range(0, len(wanted), 500):
            chunk = wanted[start : start + 500]
            rows = await self.store.fetchall(
                "SELECT album_id, checked_at FROM album_matches m"  # noqa: S608
                f" WHERE scope = ? AND album_id IN ({','.join('?' * len(chunk))})"
                " AND plan IS NOT NULL AND outcome = 'deferred'"
                " AND NOT EXISTS (SELECT 1 FROM releases WHERE album_id = m.album_id)"
                " AND NOT EXISTS (SELECT 1 FROM releases WHERE owned_album_id = m.album_id)",
                [self.scope, *chunk],
            )
            keys = [(str(r["album_id"]), float(r["checked_at"])) for r in rows]
            unread = [album for album, at in keys if (album, at) not in self._shown_plans]
            if unread:
                plans = await self.store.fetchall(
                    "SELECT album_id, checked_at, plan FROM album_matches"  # noqa: S608
                    f" WHERE scope = ? AND album_id IN ({','.join('?' * len(unread))})",
                    [self.scope, *unread],
                )
                for row in plans:
                    key = (str(row["album_id"]), float(row["checked_at"]))
                    self._shown_plans[key] = _shown(str(row["plan"] or ""))
            for key in keys:
                if key not in self._shown_plans:
                    continue  # changed between the two queries: counted next time
                self._shown_plans.move_to_end(key)
                if (plan := self._shown_plans[key]) is not None:
                    found[key[0]] = plan
            while len(self._shown_plans) > SHOWN_PLANS:
                self._shown_plans.popitem(last=False)
        return found

    async def unsettled(self, album_ids: Iterable[str]) -> set[str]:
        """The owned albums among ``album_ids`` that no release completes and that an
        administrator did not leave with their own songs: those without a match, and those
        that need a look (unless for a release that fills, completes or was chosen not to
        complete another album, or is in the library - a part of that album's release, say)
        - not filled. Search results and artist pages show the catalog's editions of these
        beside them. Albums not matched yet are not among them (their match is under way),
        nor albums an administrator chose not to complete: apps never show two albums of
        one name (owner's decision 2026-11-26)."""
        wanted = sorted({a for a in album_ids if a and "." not in a})
        found: set[str] = set()
        for start in range(0, len(wanted), 500):
            chunk = wanted[start : start + 500]
            rows = await self.store.fetchall(
                "SELECT album_id FROM album_matches m"  # noqa: S608
                f" WHERE scope = ? AND album_id IN ({','.join('?' * len(chunk))})"
                " AND (outcome = 'none' OR (outcome = 'review' AND ("
                " release_ref IS NULL OR NOT ("
                " EXISTS (SELECT 1 FROM releases WHERE ref = m.release_ref)"
                " OR EXISTS (SELECT 1 FROM album_matches o WHERE o.scope = m.scope"
                " AND o.release_ref = m.release_ref AND o.album_id != m.album_id"
                " AND o.outcome IN ('filled', 'deferred', 'complete', 'kept'))))))"
                " AND NOT EXISTS (SELECT 1 FROM releases WHERE owned_album_id = m.album_id)",
                [self.scope, *chunk],
            )
            found.update(str(r["album_id"]) for r in rows)
        return found

    async def excluded(self, album_ids: Iterable[str]) -> set[str]:
        """The owned albums among ``album_ids`` an administrator chose not to complete
        (Don't complete): search results and artist pages show no catalog album of their
        name beside them, whatever its edition. One small query per 500 albums."""
        wanted = sorted({a for a in album_ids if a and "." not in a})
        found: set[str] = set()
        for start in range(0, len(wanted), 500):
            chunk = wanted[start : start + 500]
            rows = await self.store.fetchall(
                "SELECT album_id FROM album_matches"  # noqa: S608
                f" WHERE scope = ? AND album_id IN ({','.join('?' * len(chunk))})"
                " AND outcome = 'kept'",
                [self.scope, *chunk],
            )
            found.update(str(r["album_id"]) for r in rows)
        return found

    async def completing(
        self, album_ids: Iterable[str], release_refs: Iterable[str] = ()
    ) -> dict[str, str]:
        """The owned albums shown complete (``deferred``) or matched to a release they
        have every song of (``complete``) among ``album_ids``, or completed from one of
        ``release_refs``, with that release - as it is now, also right after Change
        edition: search results and artist pages hide that release's card, not the one an
        earlier match chose, also when its title adds a guest or a kind ("Song (feat. B) -
        Single" for an owned "Song"). One small query per 500 of each."""
        albums = sorted({a for a in album_ids if a and "." not in a})
        refs = sorted({r for r in release_refs if r})
        found: dict[str, str] = {}
        for start in range(0, max(len(albums), len(refs)), 500):
            chunks = [("album_id", albums[start : start + 500]),
                      ("release_ref", refs[start : start + 500])]  # fmt: skip
            where = " OR ".join(
                f"{column} IN ({','.join('?' * len(chunk))})" for column, chunk in chunks if chunk
            )
            rows = await self.store.fetchall(
                "SELECT album_id, release_ref FROM album_matches"  # noqa: S608
                " WHERE scope = ? AND ((outcome = 'deferred' AND plan IS NOT NULL)"
                f" OR outcome = 'complete') AND release_ref IS NOT NULL AND ({where})",
                [self.scope, *(value for _, chunk in chunks for value in chunk)],
            )
            found.update((str(r["album_id"]), str(r["release_ref"])) for r in rows)
        return found

    async def not_completed(self) -> list[tuple[str, str]]:
        """The name and artist of every owned album an administrator chose not to complete
        (few: each is a person's choice), for lists that have no album entries to ask by."""
        rows = await self.store.fetchall(
            "SELECT title, artist FROM album_matches WHERE scope = ? AND outcome = 'kept'",
            [self.scope],
        )
        return [(str(r["title"] or ""), str(r["artist"] or "")) for r in rows]

    async def backed(self, release_ref: str, track: CatalogRef) -> str | None:
        """The owned song (of another album of the release) that plays for a track of
        a release shown with an owned album before its fill."""
        album_id = await self.owner(release_ref)
        row = await self._row(album_id) if album_id else None
        try:
            plan = json.loads(row["plan"]) if row is not None and row["plan"] else {}
            song = plan.get("backing", {}).get(str(track))
        except (ValueError, TypeError, AttributeError):
            return None
        return str(song) if song else None

    async def first_use(self, release: CatalogRelease, trigger: str) -> str | None:
        """Claim an owned album for this exact release before a standalone commit.

        Existing plans retain priority. Otherwise the owned albums of the release's artist
        and title (``_same_title``: all of them, or refused) that have every owned
        recording on it are compatible: exactly one is claimed; several are refused (the
        owner resolves duplicates). With none, an owned album that is the same album as the
        release (``matching/albums.py``: the same name and a shared recording, else the same
        year and covers that do not clearly differ; of several, the one with the most songs)
        is claimed all the same: the release's songs it lacks are added into it, its own
        songs - also those the release has in another recording - staying as they are, so
        that apps never show two albums of one name. Without one
        (another album of the same name and another year, another edition): None, and the
        caller commits the release as its own album - unless Navidrome could put its songs
        into one of those owned albums (``_would_group``): refused before anything is
        written. An owned album a match found to have every song of this exact release
        (``exact``) is returned as it is, nothing written: the release is that album. Once
        an album is claimed, every refusal propagates: the caller must never retry it as a
        standalone catalog album. The songs added to a claimed album are the
        installation's own addition: they never count against the daily limit of the
        account whose use it is.
        """
        ref = str(release.ref)
        album_id = await self._claim(release)
        if album_id is None:
            return None  # no owned album fits: the release is an album of its own
        group = await self._group_key(album_id)
        # Same order as ordinary fills/choices/keep; never hold the engine lock first.
        async with self._locks.hold(group), self._locks.hold(album_id):
            if await self._in_library(ref):
                return album_id  # another first use or normal fill won the race
            if await self._filled(album_id):
                raise ChoiceRefused(
                    "the owned album is already filled from another release", category="owned_plan"
                )
            owned = await self._owned(album_id)
            if owned is None:
                return None  # no owned files remain: ordinary standalone commit is safe
            row = await self._row(album_id)
            outcome = str(row["outcome"]) if row is not None else ""
            if (
                outcome == "complete"
                and row["release_ref"] == ref
                and _every_track(owned, release) is not None
            ):
                # A match found the album to have every song of this very release (its
                # title may add a guest or "- Single"): it is that album, nothing to add.
                return album_id
            if (
                title_key(owned.title) != title_key(release.title)
                or not same_artist(owned.artist, release.artist)
                or group != f"group:{title_key(owned.title)}"
            ):
                raise ChoiceRefused(
                    "the owned album changed during preparation", category="owned_plan"
                )
            if outcome in ("kept", "review"):
                # An administrator chose not to complete it, or completing it would mix two
                # albums: whatever its files say now, nothing completes it here.
                raise ChoiceRefused(
                    "the owned album has a settled match or owner decision",
                    category="owned_decision",
                )
            # An edition of its own (a saved plan, also one a failed fill kept): only that
            # edition completes it, whatever its files say now.
            edition = row is not None and bool(row["plan"]) and outcome in ("deferred", "failed")
            # An album of the release's very name that its files or a match found complete
            # takes the bigger edition's other songs on their first use (a star, a playlist
            # entry), never a second album beside it; nothing else pads it.
            named = same_name(album_facts(owned), release_facts(release))
            completing = (
                named and not edition and (complete_by_tags(owned) or outcome == "complete")
            )
            if row is not None:
                settled = outcome not in ("none", "deferred", "failed")
                if settled and not completing:
                    raise ChoiceRefused(
                        "the owned album has a settled match or owner decision",
                        category="owned_decision",
                    )
                if outcome == "failed" and not self._retry_due(row):
                    raise ChoiceRefused(
                        "the owned album is waiting after a failed fill", category="owned_retry"
                    )
            # A saved plan still fits while the owned songs are as it saw them and each is
            # still its track's recording (``_planned``), as views ask:
            # a new year, or an ISRC that does not contradict the release, keeps the album
            # shown complete and fillable. Every owned recording is checked again below.
            if await self._part_of(owned) is not None:
                raise ChoiceRefused(
                    "the owned album is part of an existing filled release", category="owned_plan"
                )
            # (Completing: the match that found the album complete is no plan to keep.) A
            # saved plan is looked at first: its own release completes the album, as the
            # album's use does, whatever the files' track totals say by now; any other
            # release never does.
            planned = None if completing else await self._planned(album_id, owned, recover=True)
            if planned is not None and planned.release is not None:
                if _release_identity(planned.release) != _release_identity(release):
                    raise ChoiceRefused(
                        "the exact release differs from the owned album plan", category="owned_plan"
                    )
            elif complete_by_tags(owned) and not completing:
                raise ChoiceRefused(
                    "the owned files' track totals say every track is there",
                    category="owned_complete",
                )
            if not editions_agree(owned, release):
                raise ChoiceRefused(
                    "the exact release has a different clean or explicit edition",
                    category="owned_incompatible",
                )
            links = confirm(owned, release)
            joining = links is None
            if links is None:
                # Not every owned recording is on it: the same album all the same takes the
                # release's other songs beside its own (``_same_album``).
                if not await self._same_album(owned, release):
                    raise ChoiceRefused(
                        "an owned recording is not on the exact release",
                        category="owned_incompatible",
                    )
                links = joined_links(owned, release)
            if planned is not None and planned.release is not None:
                # (Joining: the plan the cleanup left when it took this release's songs
                # out of the album - they come back as they were.)
                decision = planned
                decision.shares = decision.shares or joining
            else:
                if row is not None and row["plan"] and row["outcome"] != "none" and not completing:
                    # A plan whose files changed, or a fill failure retaining its plan:
                    # do not discard its recovery/numbering/part decisions implicitly.
                    raise ChoiceRefused(
                        "the owned album plan needs to be matched again", category="owned_plan"
                    )
                reason = JOINED if joining or completing else ""
                decision = Decision("filled", reason, release, links, [ref], ref)
                # The same album keeps the release's numbering: an added song may share a
                # disc and number with an owned song (another recording of it, say).
                decision.shares = joining
            if (why := unfit(owned, release, links, picking=decision.shares)) is not None:
                raise ChoiceRefused(why, category="owned_incompatible")
            decision.release = release
            # Every current owned recording on the exact release (joining: those it has).
            decision.links = links
            if len(links) == len(release.tracks):
                # Native completeness does not establish a catalog mapping. Preserve the
                # complete owned album instead of materializing another album beside it.
                raise ChoiceRefused(
                    "every recording of the exact release is already owned",
                    category="owned_complete",
                )
            try:
                # Completing the person's own album: never counted against their daily
                # limit of added releases (owner's decision 2026-11-26).
                with adding_for(None):
                    await self._materialize(album_id, owned, decision, trigger)
            except (ApprovalRefused, DailyLimitReached):
                # A playlist's or collection's own approval: the album's fill did not fail
                # (no wait before it is filled, by this operation or another).
                raise
            except (CatalogError, NavidromeError, MaterializeError) as exc:
                # Preserve the old plan/ref and ordinary failure backoff for recovery -
                # unless Navidrome kept the songs apart from the album: that needs a look.
                failed = _failure(exc, ref) or Decision("failed", "the owned album fill failed")
                await self._record(album_id, failed, owned, begun=True)
                raise
            if decision.outcome != "filled":
                raise ChoiceRefused("the owned album could not be filled from the exact release")
            await self._record(album_id, decision, owned, begun=True)
            await self._record_parts(owned, decision, begun=True)
            return album_id

    async def _claim(self, release: CatalogRelease, *, quiet: bool = False) -> str | None:
        """The owned album a first use of the exact release would complete (``first_use``,
        before its locks), None when it is an album of its own; ``ChoiceRefused`` when it
        is refused before anything is written. ``quiet``: nothing logged (a look)."""
        ref = str(release.ref)
        album_id = await self.owner(ref) or await self.exact(ref)
        if album_id is not None and await self._owned(album_id) is None:
            album_id = None  # a saved plan or match outlived its owned files
        if album_id is not None:
            return album_id
        rule = await self._rule()
        if rule.by_folder:
            # Navidrome groups by folder: placeholders, in their own folder, never join an
            # owned album, so the release is an album of its own (nothing to complete).
            return None
        found = await self._same_title(release)
        compatible = [o for _, o in found if confirm(o, release) is not None]
        if len(compatible) > 1:
            raise ChoiceRefused(
                "the exact release fits several owned albums", category="owned_ambiguous"
            )
        if compatible:
            return compatible[0].id
        same = [o for _, o in found if await self._same_album(o, release)]
        if same:
            # Several albums of one name (already in the library): the fullest.
            album_id = max(same, key=lambda o: (len(o.songs), o.id)).id
            if not quiet:
                log.info("first use of %s: the same album as %s, its songs added there",
                         ref, _named(next(o for o in same if o.id == album_id)))  # fmt: skip
            return album_id
        grouped = next((o for e, o in found if _would_group(e, release, rule)), None)
        if grouped is not None:
            # Navidrome keeps a rolled-back placeholder as a missing song of the album it
            # joined: refused before writing, not undone after.
            if not quiet:
                log.info("first use of %s refused: its songs would join %s",
                         ref, _named(grouped))  # fmt: skip
            raise ChoiceRefused(
                "the release's songs would join an owned album", category="album_collision"
            )
        return None

    async def _rule(self) -> AlbumRule:
        """The library's album rule (``navidrome/album_rule.py``; without one: Navidrome's
        default)."""
        grouping = self.engine.grouping
        return await grouping.rule() if grouping is not None else AlbumRule.parse(DEFAULT_RULE)

    async def claims(self, release: CatalogRelease) -> bool:
        """Whether a first use of the exact release would go to an owned album rather than
        add it as an album of its own (a look, nothing written): its songs then complete
        the person's own album, for nobody's daily limit - also before the background check
        saved that album's match - or the use is refused without writing. ``first_use``
        decides again under the album's locks; a release added as an album of its own after
        all is counted at its write. Navidrome not answering: False."""
        try:
            return await self._claim(release, quiet=True) is not None
        except ChoiceRefused:
            return True  # (refused without writing: nothing to count)
        except NavidromeError:
            return False

    async def _same_title(self, release: CatalogRelease) -> list[tuple[dict[str, Any], OwnedAlbum]]:
        """(Navidrome's album entry, the owned album) for every owned album of the
        release's artist and title (edition words aside): Navidrome's album searches for
        each credited name ("A feat. B": A and B) and for the release's core title, merged.
        The artist search finds a title written otherwise ("NightLetters"), the title search
        an artist written otherwise ("ACDC" for "AC/DC"). Each search is one request for
        all of its albums (one consistent answer, never pages a library change can shift).
        Refused beyond ``lookup_limit`` albums in all, beyond ``LOOKUP_NAMES`` names, or
        with nothing Navidrome would search for (it ignores a one-letter search): an
        incomplete list cannot show that no other owned album fits. An uncredited release
        is looked for by its title alone (no album is compatible with it, but one may be
        grouped with it)."""
        names = list({fold(n): n for n in credit_names(release.artist) if fold(n)}.values())
        if not names and fold(release.artist):
            names = [release.artist]
        if len(names) > LOOKUP_NAMES:
            raise ChoiceRefused("the owned album lookup is too large", category="owned_ambiguous")
        queries = {" ".join(q.split()).lower(): q for q in (*names, core_title(release.title))}
        searchable = [query for query in queries.values() if len(fold(query)) >= 2]
        if not searchable:
            raise ChoiceRefused(
                "the owned album lookup has nothing to search for", category="owned_ambiguous"
            )
        entries: dict[str, dict[str, Any]] = {}
        read = 0
        for query in searchable:
            left = self.lookup_limit - read
            albums = await self._found(query, left + 1)
            if len(albums) > left:
                raise ChoiceRefused(
                    "the owned album lookup is too large", category="owned_ambiguous"
                )
            read += len(albums)
            for entry in albums:
                entries.setdefault(str(entry.get("id") or ""), entry)
        found: list[tuple[dict[str, Any], OwnedAlbum]] = []
        for ident, entry in entries.items():
            if (
                ident
                and title_key(entry.get("name")) == title_key(release.title)
                and (not names or same_artist(entry.get("artist"), release.artist))
                and (owned := await self._owned(ident)) is not None
            ):
                found.append((entry, owned))
        return found

    async def _same_album(self, owned: OwnedAlbum, release: CatalogRelease) -> bool:
        """Whether the owned album is the release's album (``matching/albums.py``): the
        same name as apps show it and a shared recording, else the same year and covers
        that do not clearly differ. A clean or explicit edition the owned album says it is
        not is another edition (an album of its own, as before)."""
        if owned.clean is not None and (
            (owned.clean and release.explicit) or (not owned.clean and release.clean)
        ):
            return False
        mine, theirs = album_facts(owned), release_facts(release)
        if not same_name(mine, theirs):
            return False
        if pairs(theirs.songs, mine.songs):
            return True
        if mine.year and theirs.year and mine.year != theirs.year:
            return False
        try:
            differ = covers.differ(
                await self._owned_cover(owned), await self._release_cover(release)
            )
        except (NavidromeError, CatalogError, OSError) as exc:
            log.info("covers not compared: %s", type(exc).__name__)
            differ = None  # cannot tell: the same year decides
        return same_album(mine, theirs, covers_differ=lambda: differ)

    async def _owned_cover(self, owned: OwnedAlbum) -> int | None:
        """The owned album's cover fingerprint, as Navidrome picks the picture by default:
        a cover, folder or front image beside its first song, else the picture in that
        file (None: none, or it cannot be read)."""
        album = await self.engine.owned_album(owned.id)
        if not album.songs:
            return None
        first = sorted(album.songs, key=lambda s: (s.get("discNumber", 0), s.get("trackNumber", 0)))
        path = self.engine.layout.absolute(str(first[0]["path"]))
        try:
            picture = await anyio.to_thread.run_sync(_album_picture, path)
        except OSError:
            return None
        return await covers.fingerprint(picture) if picture else None

    async def _release_cover(self, release: CatalogRelease) -> int | None:
        url = artwork_url(release.artwork_template, COVER_SIZE)
        if url is None:
            return None
        try:
            data, _ = await self.matcher.catalog.artwork(url)
        except CatalogError:
            return None
        return await covers.fingerprint(data)

    async def _found(self, query: str, count: int) -> list[dict[str, Any]]:
        """Navidrome's first ``count`` albums for a search, in one request."""
        answer = await self.navidrome.subsonic(
            "search3",
            [
                ("query", " ".join(query.split())),
                ("albumCount", str(count)),
                ("artistCount", "0"),
                ("songCount", "0"),
            ],
        )
        return list(answer.get("searchResult3", {}).get("album", []))

    async def saved_release(self, release_ref: str) -> CatalogRelease | None:
        """A valid saved owned plan, without a catalog request or any library write.

        First use rechecks it under the group/album locks, and the engine still checks
        the actual release against any frozen approval. Legacy plans retain their
        historical fingerprint validation; newer plans also check all matcher inputs.
        """
        album_id = await self.owner(release_ref)
        if album_id is None:
            return None
        owned = await self._owned(album_id)
        if owned is None:
            return None
        row = await self._row(album_id)
        if row is None or (
            row["owned_fingerprint"] and row["owned_fingerprint"] != owned_fingerprint(owned)
        ):
            return None
        decision = await self._planned(album_id, owned, recover=True)
        if decision is None or decision.release is None or str(decision.release.ref) != release_ref:
            return None
        return decision.release

    async def matched_release(self, release: CatalogRelease) -> CatalogRelease | None:
        """An existing, still-valid owned-album plan for this title and artist.

        This lookup is read-only. A preview may prefer this edition's recordings.
        """
        rows = await self.store.fetchall(
            "SELECT album_id FROM album_matches WHERE scope=? AND plan IS NOT NULL"
            " AND json_valid(plan) AND outcome = 'deferred'"
            " AND json_extract(plan, '$.release.title')=?"
            " AND json_extract(plan, '$.release.artist')=? ORDER BY album_id",
            [self.scope, release.title, release.artist],
        )
        for row in rows:
            owned = await self._owned(str(row["album_id"]))
            if owned is None:
                continue
            decision = await self._planned(owned.id, owned)
            if decision and decision.outcome == "filled" and decision.release:
                return decision.release
        return None

    async def fill_album(
        self, album_id: str, trigger: str, *, release_ref: str | None = None
    ) -> Decision | None:
        """Fill an owned album shown complete, on its first use (``trigger``: the use).
        The installation's own addition: never counted against the daily limit of the
        account whose use it is. ``release_ref``: the use was of that release's song (an
        old ID of a fill the cleanup took out) - the album is filled only while that
        release is its plan, checked under its locks; else nothing is done (None)."""
        with adding_for(None):
            decision = await self.fill(album_id, trigger=trigger, release_ref=release_ref)
        if decision is not None and decision.outcome == "failed":
            log.info("fill on first use (%s) failed: %s", trigger, decision.reason)
        return decision

    def exposed(self, client: tuple[str, str], album_ids: Iterable[str]) -> None:
        """Albums a search result or an artist page shows to ``client``: the first few are
        matched in the background, in the order they came, ahead of the (later) background
        check - unless the client has been shown many in a short time (walking pages)."""
        wanted = [a for a in album_ids if a and "." not in a][:PER_ANSWER]
        kept = [a for a in wanted if self.exposures.note(client, a) is Burst.NO]
        self._enqueue(kept)

    def _enqueue(self, album_ids: Iterable[str]) -> None:
        if self.spawn is None:
            return
        for album_id in album_ids:
            if album_id not in self._queued and len(self._queue) < MAX_QUEUED:
                self._queue.append(album_id)
                self._queued.add(album_id)
        if self._queue and not self._working:
            self._working = True
            self.spawn(self._work)

    async def _work(self) -> None:
        """One background match at a time, with a pause after each that asked the
        catalog: background matching stays near one request a second."""
        try:
            while self._queue:
                album_id = self._queue.pop(0)
                try:
                    if await self._candidate(album_id, background=True):
                        await self._start(album_id, background=True).wait()
                        await anyio.sleep(self.pause)
                except Exception as exc:  # the next album still gets its turn
                    log.warning("background match failed: %s", type(exc).__name__)
                finally:
                    self._queued.discard(album_id)
        finally:
            self._working = False

    def _start(self, album_id: str, *, background: bool = False) -> anyio.Event:
        """The album's match, started once (in the background when possible); it fills
        nothing. ``background``: a background match (a deferred album is left as it is)."""
        running = self._running.get(album_id)
        if running is not None:
            return running
        done = self._running[album_id] = anyio.Event()

        async def run() -> None:
            try:
                await self.fill(album_id, background=background)
            except Exception as exc:  # recorded as failed by fill(); never in the way
                log.warning("fill of an album failed: %s", type(exc).__name__)
            finally:
                self._running.pop(album_id, None)
                done.set()

        assert self.spawn is not None
        self.spawn(run)
        return done

    # --- the background check's turn ---------------------------------------------------------

    async def wait_idle(self) -> None:
        """Until the background check may go on: opened and shown albums go first, and
        nothing is asked while the catalog rests after failing."""
        # Several conditions, one of them a time: checked twice a second.
        while self._busy():  # noqa: ASYNC110
            await anyio.sleep(IDLE_POLL)

    def _busy(self) -> bool:
        return bool(self._queue or self._working or self._running) or self.resting

    @property
    def resting(self) -> bool:
        """The catalog failed a moment ago: nothing asks it for a while."""
        return self.clock() < self.resting_until

    # --- one album ---------------------------------------------------------------------------

    async def _candidate(
        self,
        album_id: str,
        *,
        mind_rest: bool = True,
        background: bool = False,
        owned: OwnedAlbum | None = None,
        navidrome_errors: bool = True,
        songs: int | None = None,
    ) -> bool:
        """Worth matching (or, on its first use, filling): not a catalog release, not
        filled, and not matched, a stale negative, a failure whose wait is over, an album
        found complete whose files changed since (``_complete_stale``; ``songs``: its
        number of songs now, when known), or an album shown complete - by a view (its plan
        may no longer fit the owned songs) or its first use, never by a ``background``
        match; not while the catalog rests after failing (unless ``mind_rest`` is off: the
        caller waits for the rest itself). Albums that need a look, or that an
        administrator chose not to complete, are decided: nothing matches them again by
        itself."""
        if not album_id or "." in album_id or (mind_rest and self.resting):
            return False  # nothing, a catalog ID, or resting
        if await self._filled(album_id):
            return False
        row = await self._row(album_id)
        if row is None:
            return True
        if row["outcome"] == "none":
            try:
                return await self._negative_stale(album_id, row, owned)
            except NavidromeError:
                if not navidrome_errors:
                    raise
                return False  # an outage is not new metadata or a negative match
        if row["outcome"] == "deferred":
            return not background
        if row["outcome"] == "failed":
            return self._retry_due(row)
        if row["outcome"] == "complete":
            try:
                return await self._complete_stale(album_id, row, owned, songs)
            except NavidromeError:
                if not navidrome_errors:
                    raise
                return False
        return False

    async def _complete_stale(
        self, album_id: str, row: Any, owned: OwnedAlbum | None, songs: int | None
    ) -> bool:
        """Whether an album found complete - by its files' track totals, by a release
        that has nothing more, or as perhaps a whole standard edition - is to be matched
        again because its files changed: another number of songs than then (``songs``:
        Navidrome's count now, from the background check's list, no request), or, a week
        after it was found complete, other owned songs than then (one request, within the
        run's ``complete_reads``; the same ones: not asked again for a week)."""
        if songs is None and owned is not None:
            songs = len(owned.songs)
        if songs is not None and songs != int(row["owned_songs"] or 0):
            return True
        if self.clock() - float(row["checked_at"]) < self.negative_seconds:
            return False
        if owned is None:
            if self.complete_reads <= 0:
                return False  # (a later run looks)
            self.complete_reads -= 1
        owned = owned if owned is not None else await self._owned(album_id)
        if owned is None:
            return False
        now = owned_fingerprint(owned)
        if row["owned_fingerprint"] and row["owned_fingerprint"] != now:
            return True
        # As they were (or not seen then, by an earlier version): looked at again in a week.
        await self.store.execute(
            "UPDATE album_matches SET checked_at = ?, owned_fingerprint = ?"
            " WHERE album_id = ? AND scope = ? AND outcome = 'complete'",
            [self.clock(), now, album_id, self.scope],
        )
        return False

    async def _filled(self, album_id: str) -> bool:
        """Filled already, or a catalog album."""
        found = await self.store.fetchone(
            "SELECT 1 FROM releases WHERE album_id = ? OR owned_album_id = ?", [album_id, album_id]
        )
        return found is not None

    async def _row(self, album_id: str) -> Any:
        return await self.store.fetchone(
            "SELECT outcome, reason, attempts, checked_at, plan, owned_songs, release_tracks,"
            " match_revision, owned_fingerprint, release_ref, candidates"
            " FROM album_matches WHERE album_id = ? AND scope = ?",
            [album_id, self.scope],
        )

    async def _negative_stale(
        self, album_id: str, row: Any, owned: OwnedAlbum | None = None
    ) -> bool:
        """Only negatives expire; no catalog I/O, and all callers use this same gate."""
        if row["outcome"] != "none":
            return False
        if (
            row["match_revision"] != MATCH_REVISION
            or not row["owned_fingerprint"]
            or self.clock() - float(row["checked_at"]) >= self.negative_seconds
        ):
            return True
        owned = owned if owned is not None else await self._owned(album_id)
        return owned is not None and row["owned_fingerprint"] != owned_fingerprint(owned)

    def _retry_due(self, row: Any) -> bool:
        """A failed match whose wait (doubling with each failure) is over."""
        if row["outcome"] != "failed":
            return False
        wait = min(MAX_RETRY, self.retry_seconds * 2 ** max(0, int(row["attempts"]) - 1))
        return bool(self.clock() - float(row["checked_at"]) > wait)

    async def due(self, album_id: str, *, songs: int | None = None) -> bool:
        """Whether the background check has anything to do for this album (a rest of the
        catalog aside: the check waits for it). ``songs``: its number of songs now, as the
        check's list of albums has it."""
        return await self._candidate(
            album_id, mind_rest=False, background=True, navidrome_errors=False, songs=songs
        )

    async def fill(
        self,
        album_id: str,
        *,
        matcher: Matcher | None = None,
        navidrome_errors: bool = True,
        background: bool = False,
        trigger: str | None = None,
        release_ref: str | None = None,
    ) -> Decision | None:
        """Match the album, and fill it on its first use (``trigger``: what the use is,
        also logged) if a release completes it; the outcome is kept. ``release_ref``: only
        from that release, while it is the album's saved plan (``fill_album``). Without a use, an
        album a release completes is kept as shown complete (``deferred``): nothing else
        fills. None: nothing to do (not a candidate, or not an owned album).
        ``navidrome_errors`` off: a Navidrome error is raised rather than recorded as the
        album's failure (the background check stops instead). ``background``: a background
        match, which leaves an album shown complete as it is.

        The owned albums of one release (the same artist and title apart from edition
        words) are handled together, one at a time: the release comes from the one
        with the most songs, and fills the one with the closest title."""
        try:
            group = await self._group_key(album_id)
        except NavidromeError:
            if not navidrome_errors:
                raise
            return None  # never mutate another group without its lock during an outage
        async with self._locks.hold(group), self._locks.hold(album_id), AsyncExitStack() as members:
            return await self._fill_held(
                album_id,
                members=members,
                group=group,
                matcher=matcher,
                navidrome_errors=navidrome_errors,
                background=background,
                trigger=trigger,
                release_ref=release_ref,
            )

    async def _fill_held(
        self,
        album_id: str,
        *,
        members: AsyncExitStack,
        group: str,
        matcher: Matcher | None = None,
        navidrome_errors: bool = True,
        background: bool = False,
        trigger: str | None = None,
        recheck: bool = False,
        release_ref: str | None = None,
    ) -> Decision | None:
        """The ordinary match/fill with the group and album locks held. ``recheck``: an
        administrator's Check again - matched now, whatever is saved. ``release_ref``:
        filled only from that release, while it is the album's saved plan."""
        # A saved plan is followed also while the catalog rests (it needs no catalog
        # request); a new match waits for the rest to end.
        owned: OwnedAlbum | None = None
        target: OwnedAlbum | None = None
        written = False  # files may have been written: what follows records, never asks
        row = await self._row(album_id)
        if row is not None and row["outcome"] in ("none", "complete"):
            try:
                owned = await self._owned(album_id)
            except NavidromeError:
                if not navidrome_errors:
                    raise
                return None  # leave the negative intact during a native outage
            if owned is None:
                return None
        if not recheck and not await self._candidate(
            album_id,
            background=background,
            mind_rest=False,
            owned=owned,
            navidrome_errors=navidrome_errors,
        ):
            return None
        try:
            owned = owned if owned is not None else await self._owned(album_id)
            if owned is None:
                return None  # not an owned album (or no longer there)
            if group != f"group:{title_key(owned.title)}":
                return None  # retagged while acquiring the group: retry under its new lock
            target = owned
            member_states: dict[str, dict[str, Any] | None] = {}
            part = await self._part_of(owned)
            if part is not None:
                # Its songs are on a filled album's release: another edition of that
                # release would put the same songs in two albums.
                as_part = Decision("review", part[0], None, {}, [part[2]], part[2])
                await self._record(album_id, as_part, owned)
                return as_part
            decision = None if recheck else await self._planned(album_id, owned)
            if release_ref is not None and (
                decision is None
                or decision.release is None
                or str(decision.release.ref) != release_ref
            ):
                # (An old ID of that release: its use is no use of another edition, nor of
                # a plan that no longer fits the album.)
                return None
            fresh = decision is None  # matched now (not a saved plan)
            if decision is None:
                if self.resting:
                    return None
                target, decision = await self._match_group(
                    owned,
                    matcher or self.matcher,
                    member_locks=members,
                    states=member_states,
                    preserve_decisions=row is not None and row["outcome"] == "none",
                )
                await self._check_member_states(member_states)
                if target.id != album_id and await self._filled(target.id):
                    return None  # recovery filled the target while the match waited
            if (
                decision.outcome == "filled"
                and decision.release is not None
                and decision.release.incomplete
            ):
                # A track of it could not be read: filling would leave a gap for good. It
                # is tried again later.
                decision = Decision("failed", INCOMPLETE, release_ref=decision.release_ref)
            if decision.outcome == "filled" and await self._in_library(decision.release_ref):
                # Committed as a catalog album (or filling another owned album):
                # filling this one too would show the release twice.
                decision.outcome = "review"
                decision.reason = IN_LIBRARY
            if decision.outcome == "filled" and trigger is None:
                # Shown complete; its missing songs are added when one of them is used.
                decision.outcome = "deferred"
                decision.reason = f"{decision.owned_text}: shown complete, added when used"
            if fresh and decision.picked and decision.outcome in ("filled", "deferred"):
                others = len(set(decision.candidates) - {decision.release_ref})
                log.info(
                    "album matched by an automatic pick: %s (%d owned): %s, %d other"
                    " release(s) plausible (%s)",
                    _named(target),
                    len(target.songs),
                    decision.release_ref,
                    others,
                    decision.picked,
                )
            if decision.outcome == "filled":
                written = True
                await self._materialize(target.id, target, decision, trigger)
            elif decision.outcome == "review":
                log.info(
                    "album match needs a look: %s (%d owned): %s",
                    _named(target),
                    len(target.songs),
                    decision.reason,
                )
        except (CatalogError, NavidromeError, MaterializeError) as exc:
            if isinstance(exc, NavidromeError) and not navidrome_errors:
                raise
            if isinstance(exc, DailyLimitReached):
                # Nothing was written and the album's fill did not fail (it stays shown
                # complete, with no wait before its next fill).
                raise
            reason = getattr(exc, "reason", None) or str(exc)
            named = f" for {_named(owned)}" if owned is not None else ""
            if isinstance(exc, CatalogError) and NEEDS_SIGN_IN in exc.reason:
                # The catalog's add-on needs its operator to sign in (owner's decision
                # 2026-11-12): no failure recorded, so the album stays due and is matched
                # once it answers, with no wait doubled; and no rest, the check goes on.
                log.debug("album match waits for the catalog's sign-in%s", named)
                return None
            if isinstance(exc, CatalogError) and exc.kind != "not_found":
                self.resting_until = self.clock() + self.rest_seconds
            log.info("album match failed%s: %s", named, reason)
            written_ref = decision.release_ref if written and decision is not None else None
            failed = _failure(exc, written_ref) or Decision("failed", reason)
            await self._record(album_id, failed, owned, begun=written)
            return failed
        await self._check_member_states(member_states)
        await self._record(target.id, decision, target, begun=written)
        if decision.outcome in ("filled", "deferred", "complete"):
            await self._record_parts(target, decision, begun=written)
        return decision

    async def _materialize(
        self, album_id: str, owned: OwnedAlbum, decision: Decision, trigger: str | None = None
    ) -> None:
        assert decision.release is not None
        started = time.monotonic()
        ref = str(decision.release.ref)
        # One fill of a release at a time - a first use, an edition change and a commit of
        # it alike (the release's lock): the second sees the first's result.
        async with self.engine.lock_for(ref):
            if await self._in_library(ref):
                decision.outcome = "review"
                decision.reason = IN_LIBRARY
                log.info("album match needs a look: %s (%d owned): %s (filled meanwhile)",
                         _named(owned), len(owned.songs), IN_LIBRARY)  # fmt: skip
                return
            result, planned, linked = await self.engine.materialize_held(
                decision.release,
                owned_album_id=album_id,
                links=decision.links,
                share_positions=decision.shares,
            )
        await self.engine.back_placeholders(decision.release, result, planned, linked)
        await self.replacements.landed(album_id)  # (old IDs that are songs again)
        self.fills += 1
        if result.album_id != album_id:
            decision.outcome = "review"
            decision.reason = SPLIT
        backed = 0
        for track, song in decision.backing.items():
            placeholder = result.created.get(track)
            if placeholder is not None:  # a part's owned file plays for it
                await self.engine.set_backing(placeholder, song)
                backed += 1
        playing = ""
        if backed:
            songs = "an owned song" if backed == 1 else "owned songs"
            playing = f", {backed} playing {songs} of another album"
        log.info(
            "filled %s (%s) with %d placeholder(s)%s from %s in %.1fs%s",
            _named(owned),
            decision.owned_text,
            len(result.created),
            playing,
            decision.release.ref,
            time.monotonic() - started,
            f" (first use: {trigger})" if trigger else "",
        )

    # --- one release, one album ------------------------------------------------------

    async def _group_key(self, album_id: str) -> str:
        """Serialize every compatible credit under one normalized-title lock.

        Shared-artist membership is not an equivalence relation: full artist credits
        cannot safely key group locks. Different artists sharing a title may wait too.
        """
        try:
            album = await self.navidrome.album(album_id)
        except NavidromeError as exc:
            if exc.code == 70:
                return f"album:{album_id}"  # not in Navidrome: nothing to group
            raise
        return f"group:{title_key(str(album.get('name') or ''))}"

    async def _match_group(
        self,
        owned: OwnedAlbum,
        matcher: Matcher,
        *,
        member_locks: AsyncExitStack,
        states: dict[str, dict[str, Any] | None],
        preserve_decisions: bool = False,
    ) -> tuple[OwnedAlbum, Decision]:
        """(The album the match concerns, the decision.) With other owned albums of the same
        release, the one with the most songs (the anchor) is matched; its release fills
        the album of the group with the closest title (then the most songs), the others'
        songs playing for their tracks there, and they become its parts. Otherwise the
        album is matched as it is."""
        others = await self._group(owned)
        # The title lock is already held. Keep every compatible member locked through
        # matching, materialization and recording, including a target other than owned.
        for other in sorted(others, key=lambda album: album.id):
            await member_locks.enter_async_context(self._locks.hold(other.id))
        for member in (owned, *others):
            row = await self._row(member.id)
            states[member.id] = dict(row) if row is not None else None
        if preserve_decisions:
            # Reconsidering a negative is not permission to replace another member's
            # review, saved plan, cleanup record or failure/backoff. The group may have
            # settled while this album's negative was cached. Leave that decision intact.
            for other in others:
                settled = await self._row(other.id)
                if settled is not None and settled["outcome"] != "none":
                    return owned, Decision("review", GROUP_SETTLED)
        if not others:
            return owned, Decision.of(await matcher.match(owned))
        members = [owned, *others]
        anchor = max(members, key=lambda o: (len(o.songs), o.id))
        decision = Decision.of(await matcher.match(anchor))
        release = decision.release
        if decision.outcome not in ("filled", "complete") or release is None:
            if anchor.id == owned.id:
                return owned, decision
            # Nothing shared found.
            return owned, Decision.of(await matcher.match(owned))
        confirmed = [(anchor, decision.links)] + [
            (m, links)
            for m in members
            if m.id != anchor.id and (links := confirm(m, release)) is not None
        ]
        if owned.id not in {m.id for m, _ in confirmed}:
            # Not part of the release.
            return owned, Decision.of(await matcher.match(owned))
        if decision.outcome == "complete":  # the anchor owns every track: the rest are parts
            decision.parts = [m for m, _ in confirmed if m.id != anchor.id]
            return anchor, decision
        best, links = max(confirmed, key=lambda c: (_closeness(c[0].title, release.title),
                                                    len(c[0].songs), c[0].id))  # fmt: skip
        if (
            # (A pick keeps the release's numbering: a clash leaves the closest title - unless
            # two of the tracks it would add there share a place.)
            (clashes(best, release, links) and not decision.shares)
            or doubled(release, links)
            or complete_by_tags(best)
            # (A release without track numbers of its own: only an album numbered like its
            # order is filled - the anchor is, the matcher saw to it.)
            or (not release.numbered and displaced(best, release, links))
        ):
            best, links = anchor, decision.links
        decision.links = dict(links)
        decision.backing = {}
        for member, member_links in confirmed:
            if member.id == best.id:
                continue
            for track, song in member_links.items():
                if track not in decision.links and track not in decision.backing:
                    decision.backing[track] = song
        decision.parts = [m for m, _ in confirmed if m.id != best.id]
        return best, decision

    async def _check_member_states(self, states: dict[str, dict[str, Any] | None]) -> None:
        """Do not replace a member's decision changed during an awaited match/write."""
        for album_id, before in states.items():
            row = await self._row(album_id)
            if (dict(row) if row is not None else None) != before:
                raise ChoiceRefused(
                    "the album group changed meanwhile; try again", category="owned_plan"
                )

    async def _group(self, owned: OwnedAlbum) -> list[OwnedAlbum]:
        """The other owned albums of the same album artist and title (edition words aside):
        filled ones, catalog albums and those an administrator chose not to complete
        aside."""
        wanted = title_key(owned.title)
        answer = await self.navidrome.subsonic(
            "search3",
            [("query", owned.artist or owned.title), ("albumCount", "500"),
             ("artistCount", "0"), ("songCount", "0")],
        )  # fmt: skip
        found = []
        for album in answer.get("searchResult3", {}).get("album", []):
            ident = str(album.get("id") or "")
            if (
                not ident
                or ident == owned.id
                or title_key(album.get("name")) != wanted
                or not same_artist(album.get("artist"), owned.artist)
            ):
                continue
            excluded = await self.store.fetchone(
                "SELECT 1 FROM releases WHERE album_id = ? OR owned_album_id = ?"
                " UNION SELECT 1 FROM album_matches WHERE album_id = ? AND scope = ?"
                " AND outcome = 'kept'",
                [ident, ident, ident, self.scope],
            )
            other = None if excluded else await self._owned(ident)
            if (
                other is not None
                and other.songs
                and title_key(other.title) == wanted
                and same_artist(other.artist, owned.artist)
            ):
                found.append(other)
        return found

    async def _record_parts(
        self,
        owner: OwnedAlbum,
        decision: Decision,
        *,
        conn: aiosqlite.Connection | None = None,
        begun: bool = False,
    ) -> None:
        """The matches of the release's parts - written, or, with ``conn``, as statements of
        the caller's transaction. An album an administrator chose not to complete stays
        so."""
        how = {"filled": "completed there", "deferred": "shown complete there"}.get(
            decision.outcome, "complete there"
        )
        reason = f"part of {_named(owner)} (album {owner.id}): {how}"
        query = "SELECT outcome FROM album_matches WHERE album_id = ? AND scope = ?"
        for part in decision.parts:
            if conn is None:
                row = await self.store.fetchone(query, [part.id, self.scope])
            else:
                async with conn.execute(query, [part.id, self.scope]) as cursor:
                    row = await cursor.fetchone()
            if row is not None and row["outcome"] == "kept":
                continue
            part_decision = Decision(
                "review", reason, None, {}, [str(decision.release_ref)], decision.release_ref
            )
            await self._record(part.id, part_decision, part, conn=conn, begun=begun)
            log.info("album is part of another: %s (%d owned): %s",
                     _named(part), len(part.songs), reason)  # fmt: skip

    async def _part_of(self, owned: OwnedAlbum) -> tuple[str, str, str] | None:
        """(the part reason, the album's name, the release) of an owned album that is a part
        of a filled album's release: the filled album is of the same artist and title,
        edition words aside, and every song of this album is on its release. Else None - a
        single or an edition with songs of its own is no part, whichever was filled first."""
        rows = await self.store.fetchall(
            "SELECT r.ref, r.owned_album_id, r.title, r.artist, r.data, m.title AS owner_title,"
            " m.artist AS owner_artist FROM releases r LEFT JOIN album_matches m"
            " ON m.album_id = r.owned_album_id AND m.scope = ?"
            " WHERE r.owned_album_id IS NOT NULL AND r.owned_album_id != ?",
            [self.scope, owned.id],
        )
        wanted = title_key(owned.title)
        for row in rows:
            title = str(row["owner_title"] or row["title"] or "")
            artist = str(row["owner_artist"] or row["artist"] or "")
            if title_key(title) != wanted and title_key(str(row["title"])) != wanted:
                continue
            if not same_artist(artist, owned.artist):
                continue
            try:
                release = release_from_data(json.loads(row["data"]))
            except (ValueError, KeyError, TypeError):
                continue
            if confirm(owned, release) is None:
                continue  # a song of its own: an album of its own
            name = f"{artist or '?'} - {title}"
            reason = f"part of {name} (album {row['owned_album_id']}): completed there"
            return reason, name, str(row["ref"])
        return None

    async def _in_library(self, release_ref: str | None) -> bool:
        if release_ref is None:
            return False
        row = await self.store.fetchone("SELECT 1 FROM releases WHERE ref = ?", [release_ref])
        return row is not None

    async def _planned(
        self, album_id: str, owned: OwnedAlbum, *, recover: bool = False
    ) -> Decision | None:
        """The plan of an album shown complete (``recover``: also one a failed fill kept),
        as long as its owned songs are as they were then (a retag - track totals, numbers,
        titles - can change what the album needs). Its outcome is ``filled``: what its use
        does."""
        row = await self.store.fetchone(
            "SELECT outcome, reason, release_ref, candidates, plan, picked, checked_at,"
            " match_revision, owned_fingerprint FROM album_matches"
            " WHERE album_id = ? AND scope = ?"
            " AND (outcome = 'deferred' OR (outcome = 'failed' AND ?))",
            [album_id, self.scope, recover],
        )
        if row is None or not row["plan"]:
            return None
        try:
            plan = json.loads(row["plan"])
            if plan["owned"] != _fingerprint(owned):
                return None  # the album changed since: match it again
            release = release_from_data(plan["release"]) if plan.get("release") else None
            links = {CatalogRef.parse(k): str(v) for k, v in plan.get("links", {}).items()}
            backing = {CatalogRef.parse(k): str(v) for k, v in plan.get("backing", {}).items()}
            shares = plan.get("shares") is True
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            log.info("album plan unreadable: %s", type(exc).__name__)
            return None
        if (
            release is not None
            and row["owned_fingerprint"]
            and row["owned_fingerprint"] != owned_fingerprint(owned)
            and (
                not isinstance(plan.get("evidence"), dict)
                or _replaced(owned, links, plan["evidence"])
                or _isrc_conflict(owned, release, links)
                or confirm(owned, release) != links
            )
        ):
            # Retagged since the match so that a linked song is another recording: its
            # known ISRCs replaced by others, an ISRC its track does not have, or another
            # track's. Matched again; so is a plan saved without the ISRCs it saw. A new
            # year, or an ISRC where none was known, keeps the plan.
            return None
        # Filled now on its first use (a match without a use keeps it shown complete), without
        # the reason it was shown complete for.
        if release is None or doubled(release, links):
            # (Two songs it would add share a place: a plan saved before that was refused
            # everywhere is matched again.)
            return None
        candidates = [c for c in str(row["candidates"]).split(",") if c]
        decision = Decision("filled", "", release, links, candidates, row["release_ref"])
        decision.backing = backing
        decision.picked = str(row["picked"] or "")
        decision.shares = shares or bool(decision.picked)
        return decision

    # --- an administrator's actions -----------------------------------------------------

    @contextmanager
    def guard_decisions(self, authorize: Callable[[], Awaitable[None]]) -> Iterator[None]:
        """Carry out this task's administrator actions (``change_edition``,
        ``dont_complete``, ``check_again``, ``complete_again``) only while ``authorize``
        agrees: it is asked again after the action's waits - for locks, Navidrome, the
        catalog - immediately before a decision is recorded, and refuses by raising; the
        action then ends with ``Unauthorized`` and that decision stays as it was. What
        records a write already begun (a fill's result, its failure, a removal's
        transaction) never asks: a refusal must not leave the library and its records
        apart. For someone acting through another's authority - an agent - whose authority
        can end while the action waits; the dashboard's own actions set none."""
        token = self._decision_guards.set((*self._decision_guards.get(), authorize))
        try:
            yield
        finally:
            self._decision_guards.reset(token)

    async def _decidable(self) -> None:
        """Ask this task's decision guards (``guard_decisions``); ``Unauthorized`` when one
        refuses."""
        for authorize in self._decision_guards.get():
            try:
                await authorize()
            except Exception as exc:
                reason = getattr(exc, "reason", None) or "the action is no longer authorized"
                raise Unauthorized(str(reason)) from None

    async def _expect(self, album_id: str, expected: str | None) -> None:
        """Under the album's locks: its match is still in the state the administrator was
        shown (``expected``; None: whatever it is now), else ``Changed``."""
        if expected is None:
            return
        row = await self.store.fetchone(
            "SELECT outcome, release_ref, reason, candidates, picked FROM album_matches"
            " WHERE album_id = ? AND scope = ?",
            [album_id, self.scope],
        )
        if row is None or match_state(row, await self._filled(album_id)) != expected:
            raise Changed

    def _chosen_ref(self, release_ref: str) -> CatalogRef:
        try:
            ref = CatalogRef.parse(release_ref)
        except ValueError:
            raise ChoiceRefused("not a catalog release") from None
        if ref.catalog != self.matcher.catalog.key:
            raise ChoiceRefused("a release of another catalog")
        return ref

    async def _fitting(
        self, owned: OwnedAlbum, ref: CatalogRef
    ) -> tuple[CatalogRelease, dict[CatalogRef, str], bool]:
        """(The chosen release as the catalog has it, catalog track -> owned song, whether a
        track it adds takes an owned song's disc and number): every owned song is on it,
        and it can complete the album - else ``ChoiceRefused`` with why not."""
        if complete_by_tags(owned):
            raise ChoiceRefused("the owned files' track totals say every track is there")
        try:
            release = await self.matcher.catalog.album(ref.id)
        except CatalogError as exc:
            if exc.kind == "not_found":
                raise ChoiceRefused("the catalog has no such release") from None
            raise
        if release.incomplete:
            raise ChoiceRefused("the catalog's track list of this release is incomplete")
        links = confirm(owned, release)
        if links is None:
            raise ChoiceRefused("an owned track is not on this release")
        # (Like a pick, the chosen release keeps its numbering; never two added songs at
        # one place.)
        shares = clashes(owned, release, links)
        if doubled(release, links):
            raise ChoiceRefused("the release has two tracks to add at one disc and track number")
        if not release.numbered and displaced(owned, release, links):
            raise ChoiceRefused(
                "the catalog lists this release's tracks without numbers, and the"
                " owned files are numbered differently from its order"
            )
        if await self._in_library(str(release.ref)):
            raise ChoiceRefused(IN_LIBRARY)
        return release, links, shares

    async def _considered(self, album_id: str, *first: str) -> list[str]:
        """The releases the album's match lists, ``first`` leading them."""
        row = await self.store.fetchone(
            "SELECT release_ref, candidates FROM album_matches WHERE album_id = ? AND scope = ?",
            [album_id, self.scope],
        )
        found = list(first)
        if row is not None:
            listed = [row["release_ref"], *str(row["candidates"] or "").split(",")]
            found += [ref for ref in listed if ref and ref not in found]
        return list(dict.fromkeys(found))

    async def _with_parts(
        self,
        owned: OwnedAlbum,
        decision: Decision,
        links: dict[CatalogRef, str],
        held: AsyncExitStack,
        album_id: str,
    ) -> list[str]:
        """One release, one album: the group's other albums whose songs are all on the
        decision's release become its parts - their songs play for its tracks here - (held
        locked); returns those that were parts of the album and are not on this release:
        parts no longer, matched again as albums of their own."""
        assert decision.release is not None
        others = await self._group(owned)
        for other in sorted(others, key=lambda album: album.id):
            await held.enter_async_context(self._locks.hold(other.id))
        for member in others:
            member_links = confirm(member, decision.release)
            if member_links is None:
                continue
            decision.parts.append(member)
            for track, song in member_links.items():
                if track not in links and track not in decision.backing:
                    decision.backing[track] = song
        parts = {part.id for part in decision.parts}
        return [
            member.id
            for member in others
            if member.id not in parts and await self._is_part_of(member.id, album_id)
        ]

    async def change_edition(
        self,
        album_id: str,
        release_ref: str,
        take_out: TakeOut | None,
        *,
        expected: str | None = None,
    ) -> Decision:
        """Complete the album from another release an administrator chose (Shijhon picked
        the wrong edition). The chosen release must fit the album (``ChoiceRefused``).

        Nothing of the chosen release is written here: the album is shown complete with it
        (``deferred``; ``complete`` when the release adds nothing), and its songs are added
        on the album's next use, as any album shown complete. Songs added from the old
        release are taken out first by ``take_out`` - the cleanup's removal of one release:
        nothing anyone used goes (``InUse``: the album stays as it is) - with the album's
        new match and the old songs' retired IDs written in the removal's own transaction.
        Records of releases the cleanup took out of the album before go too (their old IDs
        must not add another edition back); the chosen release's own record stays while its
        songs and their places agree with the new plan (``record_fits``), so its old IDs
        still add it back as it was - one saved with another track list goes too. The
        decision says how many songs went (``removed``). ``Changed``: the album's match is
        no longer as the administrator was shown it."""
        ref = self._chosen_ref(release_ref)
        group = await self._group_key(album_id)
        # The group's lock, then the album's, as every fill of it takes them: nothing
        # matches, fills or decides the album between its old release and its new one. The
        # group's other albums are held too, as a match of the group holds them: which of
        # them are parts of the chosen release is decided here.
        async with self._locks.hold(group), self._locks.hold(album_id), AsyncExitStack() as held:
            await self._expect(album_id, expected)
            filling = await self.store.fetchall(
                "SELECT ref FROM releases WHERE owned_album_id = ?", [album_id]
            )
            if filling:
                return await self._change_filled(album_id, ref, filling, take_out, held)
            if await self._filled(album_id):
                raise ChoiceRefused("a catalog album")
            row = await self._row(album_id)
            if row is None or row["outcome"] != "deferred":
                raise ChoiceRefused("the album is not completed")
            current = str(row["release_ref"] or "")
            if current == str(ref):
                raise ChoiceRefused("the album is completed from this release")
            owned = await self._owned(album_id)
            if owned is None:
                raise ChoiceRefused("not an owned album")
            release, links, shares = await self._fitting(owned, ref)
            chosen = str(release.ref)
            considered = await self._considered(album_id, chosen, current)
            complete = len(links) == len(release.tracks)
            decision = Decision(
                "complete" if complete else "deferred",
                CHANGED if complete else f"{len(links)} owned, of {len(release.tracks)}: {CHANGED}",
                release,
                links,
                considered,
                chosen,
            )
            decision.shares = shares
            were_parts = await self._with_parts(owned, decision, links, held, album_id)
            await self._decidable()  # (the transaction's statements do not ask)
            retired: dict[str, list[str]] = {}
            try:
                async with self.store.transaction() as conn:
                    await self._record(album_id, decision, owned, conn=conn)
                    await self._record_parts(owned, decision, conn=conn)
                    for part in were_parts:
                        await conn.execute(
                            "DELETE FROM album_matches WHERE album_id = ? AND scope = ?"
                            " AND outcome = 'review' AND reason LIKE 'part of %'",
                            [part, self.scope],
                        )
                    # (Another edition's songs the cleanup took out: their old IDs must not
                    # add them back to an album completed from this one - nor this one's,
                    # unless its record agrees with the album's new plan.)
                    retired = await self.engine.retire_records(
                        conn, album_id, keep=release, links=links
                    )
                    if retired:
                        await self.replacements.retire(conn, album_id, retired)
            finally:
                if retired:
                    with anyio.CancelScope(shield=True):
                        await self.engine.forget_records(retired)
                        await self.replacements.recorded(album_id)
            log.info(
                "%s: shown complete with %s in place of %s (an administrator's choice)",
                _named(owned),
                chosen,
                current or "its earlier release",
            )
            return decision

    async def _change_filled(
        self,
        album_id: str,
        ref: CatalogRef,
        filling: list[Any],
        take_out: TakeOut | None,
        held: AsyncExitStack,
    ) -> Decision:
        """``change_edition`` of an album songs were added to, with its locks held: the
        added songs are taken out (nobody used any of them), and in the removal's own
        transaction the chosen release becomes the album's plan and the old songs' IDs
        are retired. Nothing of the chosen release is written here: its songs are added
        on the album's next use, as any album shown complete."""
        if len(filling) > 1:
            raise ChoiceRefused("the album is filled from more than one release")
        current = str(filling[0]["ref"])
        if current == str(ref):
            raise ChoiceRefused("the album is filled from this release")
        owned = await self._owned(album_id)
        if owned is None:
            raise ChoiceRefused("not an owned album")
        if take_out is None:
            raise ChoiceRefused("songs added to it cannot be taken out here")
        release, links, shares = await self._fitting(owned, ref)
        chosen = str(release.ref)
        considered = await self._considered(album_id, chosen, current)
        complete = len(links) == len(release.tracks)
        # The album's match once its old release is out, in the removal's transaction:
        # complete with the chosen release when it adds nothing; else its plan.
        planned = Decision(
            "complete" if complete else "deferred",
            CHANGED if complete else f"{len(links)} owned, of {len(release.tracks)}: {CHANGED}",
            release,
            links,
            considered,
            chosen,
        )
        planned.shares = shares
        were_parts = await self._with_parts(owned, planned, links, held, album_id)
        if not complete:
            planned.reason = f"{planned.owned_text}: {CHANGED}"
        # (The songs as they are now; the removal retires those it takes out, read under
        # the release's lock - also a track a reading adds before it takes the lock.)
        songs = [
            str(row["song_id"])
            for row in await self.store.fetchall(
                "SELECT song_id FROM placeholders WHERE release_ref = ?", [current]
            )
        ]
        replacements = self.replacements
        retired: dict[str, list[str]] = {}
        went: list[str] = []

        async def also(conn: aiosqlite.Connection) -> None:
            """With the old release's rows, in one transaction: the album's new match
            (a plan its next use fills), its parts, and the IDs of the songs this removal
            takes out retired (its own rows, read in it) - the records of other releases
            the cleanup took out of it too (the chosen one's stays while it agrees with the
            new plan: its old IDs add it back as it was)."""
            async with conn.execute(
                "SELECT song_id FROM placeholders WHERE release_ref = ?", [current]
            ) as cursor:
                went[:] = [str(r["song_id"]) for r in await cursor.fetchall()]
            waiting(went)  # (uses of them wait until their record is read)
            await self._record(album_id, planned, owned, conn=conn)
            await self._record_parts(owned, planned, conn=conn)
            for part in were_parts:
                await conn.execute(
                    "DELETE FROM album_matches WHERE album_id = ? AND scope = ?"
                    " AND outcome = 'review' AND reason LIKE 'part of %'",
                    [part, self.scope],
                )
            retired.update(
                await self.engine.retire_records(conn, album_id, keep=release, links=links)
            )
            await replacements.retire(conn, album_id, {current: went, **retired})

        await self._decidable()  # (the removal's statements do not ask)
        # Until the removal ends, a use of one of the old songs that reaches Shijhon waits
        # (``Replacements``) - of those read here, and of any the removal takes out of the
        # old release; afterwards it is not found, unless a song has its ID again.
        async with replacements.under_way(album_id, songs, ref=current) as waiting:
            try:
                taken = await take_out(current, also)
            except Exception:
                # A failure once the removal's transaction was done (its last steps)
                # does not undo it: the album is the chosen release's plan.
                if await self._in_library(current):
                    raise  # nothing went: as it was
                taken = Removal(removed=len(went or songs))
            finally:
                # Whatever became of it - also a stop right after its transaction -
                # what it wrote is known to the requests that look IDs up.
                with anyio.CancelScope(shield=True):
                    await replacements.recorded(album_id)
                    await self.engine.forget_records(retired)
        if taken.refused:
            raise ChoiceRefused(taken.refused)
        if taken.kept:
            raise InUse(taken.kept)
        if not taken.removed:
            raise ChoiceRefused("no song added to it could be taken out")
        log.info(
            "%s: %d song(s) of %s taken out for another release an administrator chose (%s), %s",
            _named(owned),
            taken.removed,
            current,
            chosen,
            "which adds nothing" if complete else "its songs added when one is used",
        )
        planned.removed = taken.removed
        return planned

    async def _is_part_of(self, part_id: str, album_id: str) -> bool:
        """Whether the album's saved match says it is a part of ``album_id``."""
        row = await self.store.fetchone(
            "SELECT reason FROM album_matches WHERE album_id = ? AND scope = ?"
            " AND outcome = 'review'",
            [part_id, self.scope],
        )
        reason = str(row["reason"] or "") if row is not None else ""
        return reason.startswith("part of ") and f"(album {album_id})" in reason

    async def finish_change(self, album_id: str) -> str:
        """Finish a replacement a stop or a failed fill left (``change_edition``): the album
        is filled from the chosen release, by the plan its removal wrote. Returns "filled",
        or "gone" when nothing is left to finish - the album is filled, or its match is no
        longer that plan (an administrator decided otherwise, its files changed). Any failure is
        raised: the caller counts it (``Replacements.settle``: tried again later, a few
        times; then only the album's next use, or the next start, fills it)."""
        replacements = self.replacements
        group = await self._group_key(album_id)
        async with self._locks.hold(group), self._locks.hold(album_id):
            left = await replacements.unfinished(album_id)
            if left is None:
                return "gone"
            row = await self._row(album_id)
            owned = await self._owned(album_id)
            decision = None
            if owned is not None and row is not None and row["release_ref"] == left.new_ref:
                decision = await self._planned(album_id, owned, recover=True)
            if decision is not None:
                decision.reason = CHANGED
            if await self._filled(album_id):
                # Filled meanwhile (a use) - or a stop came between the chosen release's
                # songs and the album's match, which is written now.
                done = decision is not None and await self._in_library(left.new_ref)
                if done and decision is not None and row["outcome"] == "deferred":
                    await self._record(album_id, decision, owned)
                await replacements.finished(album_id)
                return "filled" if done else "gone"
            if decision is None or decision.release is None or owned is None:
                await replacements.finished(album_id)
                return "gone"
            await self._materialize(album_id, owned, decision, "a release change")
            await self._record(album_id, decision, owned)
            await replacements.finished(album_id)
            return "filled" if decision.outcome == "filled" else "gone"

    async def dont_complete(
        self, album_id: str, take_out: TakeOut | None, *, expected: str | None = None
    ) -> Decision:
        """Leave the album with only its own songs (an administrator's choice): it is not
        matched again in this scope until Complete again (``complete_again``), and the
        catalog's albums of its name are not shown beside it. Songs added to it are taken
        out first by ``take_out``, as the cleanup takes a release out - only when nobody
        has used any of them (``InUse``: the album stays as it is) - with the album's match
        written in the removal's own transaction, and without the cleanup's record of them,
        so their old IDs never bring them back. The decision says how many songs went
        (``removed``). Raises ``ChoiceRefused`` for a catalog album, an album that is not
        owned, is complete or is left so already; ``Changed`` when its match is no longer
        as the administrator was shown it. Its parts stay its parts."""
        group = await self._group_key(album_id)
        async with self._locks.hold(group), self._locks.hold(album_id):
            await self._expect(album_id, expected)
            filling = await self.store.fetchall(
                "SELECT ref FROM releases WHERE owned_album_id = ?", [album_id]
            )
            if not filling and await self._filled(album_id):
                raise ChoiceRefused("a catalog album")
            if len(filling) > 1:
                raise ChoiceRefused("the album is filled from more than one release")
            owned = await self._owned(album_id)
            if owned is None:
                raise ChoiceRefused("not an owned album")
            row = await self._row(album_id)
            if row is not None and row["reason"] == FILES_KEPT:
                raise ChoiceRefused("the album was kept as is")
            if row is not None and row["outcome"] == "kept" and not filling:
                raise ChoiceRefused("it is left with its own songs already")
            if row is not None and row["outcome"] == "complete" and not filling:
                raise ChoiceRefused("the album is complete: nothing would be added to it")
            candidates = [c for c in str(row["candidates"] if row else "").split(",") if c]
            release = (row["release_ref"] if row else None) or None
            decision = Decision("kept", NOT_COMPLETED, None, {}, candidates, release)
            retired: dict[str, list[str]] = {}
            if not filling:
                await self._decidable()  # (the transaction's statements do not ask)
                try:
                    async with self.store.transaction() as conn:
                        await self._record(album_id, decision, owned, conn=conn)
                        # (Songs the cleanup took out of it: their old IDs add nothing back.)
                        retired = await self.engine.retire_records(conn, album_id)
                        if retired:
                            await self.replacements.retire(conn, album_id, retired)
                finally:
                    if retired:
                        with anyio.CancelScope(shield=True):
                            await self.engine.forget_records(retired)
                            await self.replacements.recorded(album_id)
                log.info("%s: not completed (an administrator's choice)", _named(owned))
                return decision
            if take_out is None:
                raise ChoiceRefused("songs added to it cannot be taken out here")
            current = str(filling[0]["ref"])

            async def also(conn: aiosqlite.Connection) -> None:
                """With the release's rows, in one transaction: the album's match, and the
                records of releases the cleanup took out of it before retired."""
                await self._record(album_id, decision, owned, conn=conn)
                retired.update(await self.engine.retire_records(conn, album_id))
                if retired:
                    await self.replacements.retire(conn, album_id, retired)

            await self._decidable()  # (the removal's statements do not ask)
            try:
                taken = await take_out(current, also)
            finally:
                if retired:
                    with anyio.CancelScope(shield=True):
                        await self.engine.forget_records(retired)
                        await self.replacements.recorded(album_id)
            if taken.refused:
                raise ChoiceRefused(taken.refused)
            if taken.kept:
                raise InUse(taken.kept)
            if not taken.removed:
                raise ChoiceRefused("no song added to it could be taken out")
            decision.removed = taken.removed
            log.info(
                "%s: %d song(s) of %s taken out, not completed (an administrator's choice)",
                _named(owned),
                taken.removed,
                current,
            )
            return decision

    async def taken_out(
        self, album_id: str, release_ref: str
    ) -> Callable[[aiosqlite.Connection], Awaitable[None]] | None:
        """The album's match once the cleanup takes its fill out: as a deferred album
        with the fill's plan - shown complete again, filled on its next use. Statements for
        the removal's transaction, which build the plan from the removal's own record of the
        release (written just before them in that transaction, under the release's lock):
        the same track list and rows as the record whose old IDs add it back - also when a
        track list's reading added a track since this was asked. None when the album or its
        release is not there as a fill (then it is not taken out)."""
        release = await self.store.fetchone(
            "SELECT owned_album_id FROM releases WHERE ref = ?", [release_ref]
        )
        if release is None or release["owned_album_id"] != album_id:
            return None
        owned = await self._owned(album_id)
        if owned is None:
            return None

        async def write(conn: aiosqlite.Connection) -> None:
            async with conn.execute(
                "SELECT record FROM removed_releases WHERE ref = ?", [release_ref]
            ) as cursor:
                kept = await cursor.fetchone()
            if kept is None:  # (the removal keeps no record: nothing to plan from)
                raise MaterializeError("the removal of a fill keeps no record of it")
            record = json.loads(kept["record"])
            if record["release"]["owned_album_id"] != album_id:
                raise MaterializeError("the fill taken out is another album's")
            data = json.loads(record["release"]["data"])
            links = {str(r["track_ref"]): str(r["song_id"]) for r in record["links"] if r["owned"]}
            placed = record["placeholders"]
            # Every song the record keeps is a track of the plan (one a song's commit added
            # from a later listing is not in the release's saved data): the record agrees
            # with the plan, and its old IDs add each back as it was.
            saved = release_from_data(data)
            listed = {str(track.ref) for track in saved.tracks}
            more = [
                _placed_track(r, saved.ref) for r in placed if str(r["track_ref"]) not in listed
            ]
            if more:
                tracks = sorted((*saved.tracks, *more), key=lambda t: (t.disc, t.number))
                data = release_data(replace(saved, tracks=tuple(tracks)))
            backing = {
                str(r["track_ref"]): str(r["backing_song_id"])
                for r in placed
                if r["backing_song_id"]
            }
            plan: dict[str, Any] = {
                "owned": _fingerprint(owned),
                "release": data,
                "links": links,
                "backing": backing,
                "evidence": _evidence(owned, {CatalogRef.parse(k): v for k, v in links.items()}),
            }
            # Added back as it was: where a track shares a disc and number with an owned
            # song (a picked release keeps its numbering), it shares them again.
            owned_at = {(song.disc, song.number) for song in owned.songs}
            if any((int(r["disc"]), int(r["track"])) in owned_at for r in placed):
                plan["shares"] = True
            now = self.clock()
            reason = (
                "its added songs were taken out as unused"
                f" ({time.strftime('%Y-%m-%d', time.localtime(now))}): shown complete, added"
                " again when used"
            )
            await conn.execute(
                "INSERT INTO album_matches (album_id, scope, outcome, release_ref, reason,"
                " checked_at, plan, title, artist, owned_songs, release_tracks)"
                " VALUES (?, ?, 'deferred', ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (album_id, scope) DO UPDATE SET outcome = 'deferred',"
                " release_ref = excluded.release_ref, reason = excluded.reason, attempts = 0,"
                " checked_at = excluded.checked_at, plan = excluded.plan,"
                " title = excluded.title, artist = excluded.artist,"
                " owned_songs = excluded.owned_songs, release_tracks = excluded.release_tracks",
                [album_id, self.scope, release_ref, reason, now, json.dumps(plan), owned.title,
                 owned.artist, len(links) + len(backing), len(data.get("tracks") or ())],
            )  # fmt: skip
            self._any_shown = None  # asked again at the next list

        return write

    async def keep_as_is(self, album_id: str, *, reopen: bool, expected: str | None) -> None:
        """Acknowledge missing originals without removing or retiring any songs."""
        # This only updates the existing match for one album. It must also work
        # while Navidrome is offline, without a group lookup or a rescan.
        async with self._locks.hold(album_id):
            await self._expect(album_id, expected)
            before, after = (FILES_KEPT, FILES_CHANGED) if reopen else (FILES_CHANGED, FILES_KEPT)
            await self._decidable()
            async with self.store.transaction() as conn:
                updated = await conn.execute(
                    "UPDATE album_matches SET reason=?,checked_at=? WHERE album_id=? AND scope=?"
                    " AND outcome='review' AND reason=? AND EXISTS (SELECT 1 FROM releases r"
                    " WHERE r.ref=album_matches.release_ref"
                    " AND r.owned_album_id=album_matches.album_id"
                    " AND r.removing_at IS NULL)",
                    [after, self.clock(), album_id, self.scope, before],
                )
                if updated.rowcount != 1:
                    raise Changed

    async def repair_missing(
        self,
        album_id: str,
        refresh: Refresh,
        *,
        expected: str | None = None,
        snapshot: str,
        automatic: bool = False,
    ) -> int:
        """Replace only missing original links of the edition already in the library."""
        group = await self._group_key(album_id)
        async with self._locks.hold(group), self._locks.hold(album_id):
            await self._expect(album_id, expected)
            row = await self._row(album_id)
            if not row or row["outcome"] != "review" or row["reason"] != FILES_CHANGED:
                raise Changed
            ref = str(row["release_ref"])
            if self._chosen_ref(ref).catalog != refresh.catalog.key:
                raise ChoiceRefused("this edition belongs to a different catalog")
            before = await inspect_album(self.store, self.navidrome, album_id, ref)
            if before is None or before.state != snapshot:
                raise Changed
            if before.blocked:
                raise ChoiceRefused(before.blocked)
            fresh = await refresh.read(ref)
            if not before.confirms(fresh, automatic=automatic):
                raise ChoiceRefused(
                    "the catalog no longer confirms the same recordings and positions"
                )
            async with self.engine.lock_for(ref):
                await self.engine.settle(ref)
                await self._expect(album_id, expected)
                gaps = await inspect_album(self.store, self.navidrome, album_id, ref)
                if gaps != before:
                    raise Changed
                for song_id in gaps.missing.values():
                    original = await self.navidrome.song(song_id)
                    if original and not original.get("missing"):
                        raise ChoiceRefused("an original song moved or returned")

                async def finish(conn: aiosqlite.Connection) -> None:
                    updated = await conn.execute(
                        "UPDATE album_matches SET outcome='filled',reason='',checked_at=?,"
                        " title=coalesce(nullif(title,''),?),artist=coalesce(nullif(artist,''),?),"
                        " owned_songs=?,release_tracks=? WHERE album_id=? AND scope=?"
                        " AND outcome='review' AND reason=? AND release_ref=?",
                        [
                            self.clock(),
                            gaps.release.title,
                            gaps.release.artist,
                            gaps.owned,
                            len(gaps.release.tracks),
                            album_id,
                            self.scope,
                            FILES_CHANGED,
                            ref,
                        ],
                    )
                    if updated.rowcount != 1:
                        raise MaterializeError("the album changed during repair")

                await self._decidable()
                made, planned, linked = await self.engine.repair_held(
                    fresh, album_id, Repair(gaps.missing, gaps.present, finish)
                )
            await self.engine.back_placeholders(fresh, made, planned, linked)
            await self.replacements.landed(album_id)
            return len(made.created)

    async def files_changed(self, album_id: str, release_ref: str) -> bool:
        """Whether a completed album's own files no longer fit the songs added to it: a
        song of its own that they were matched with is gone from it (removed, or moved to
        another album). One request to Navidrome."""
        rows = await self.store.fetchall(
            "SELECT song_id FROM track_links WHERE release_ref = ? AND owned = 1", [release_ref]
        )
        linked = {str(r["song_id"]) for r in rows}
        if not linked:
            return False
        present = {
            str(s["id"])
            for s in await self.navidrome.songs_of_album(album_id)
            if not s.get("missing")
        }
        return not linked <= present

    async def note_files(self, album_id: str, release_ref: str, changed: bool) -> bool:
        """Record what the track list's reading found of a completed album's own files
        (``files_changed``): changed, it needs a look (``FILES_CHANGED``) - the songs added
        to it stay as they are, with their IDs, and nothing more is added to it -; in step
        again, it is a completed album again. Returns whether it needs a look."""
        group = await self._group_key(album_id)
        async with self._locks.hold(group), self._locks.hold(album_id):
            # A repair could have finished while the background check waited for the lock.
            if changed:
                changed = await self.files_changed(album_id, release_ref)
            return await self._note_files_held(album_id, release_ref, changed)

    async def _note_files_held(self, album_id: str, release_ref: str, changed: bool) -> bool:
        row = await self._row(album_id)
        flagged = (
            row is not None
            and row["outcome"] == "review"
            and row["reason"] in (FILES_CHANGED, FILES_KEPT)
        )
        filling = await self.store.fetchone(
            "SELECT data FROM releases WHERE ref = ? AND owned_album_id = ?",
            [release_ref, album_id],
        )
        if filling is None or changed == flagged:
            return flagged and filling is not None
        try:
            release: CatalogRelease | None = release_from_data(json.loads(filling["data"]))
        except (ValueError, KeyError, TypeError):
            release = None
        owned = await self._owned(album_id)
        candidates = [c for c in str(row["candidates"] if row else "").split(",") if c]
        outcome, reason = ("review", FILES_CHANGED) if changed else ("filled", "")
        links = {
            CatalogRef.parse(r["track_ref"]): r["song_id"]
            for r in await self.store.fetchall(
                "SELECT track_ref,song_id FROM track_links WHERE release_ref=? AND owned=1",
                [release_ref],
            )
        }
        decision = Decision(outcome, reason, release, links, candidates or [release_ref])
        decision.release_ref = release_ref
        await self._record(album_id, decision, owned, begun=True)
        name = _named(owned) if owned is not None else f"album {album_id}"
        if changed:
            log.info("album needs a look: %s: %s (the added songs stay)", name, FILES_CHANGED)
        else:
            log.info("%s: its own files fit the songs added to it again", name)
        return changed

    async def stand_ins_due(
        self, counts: Iterable[tuple[str, int, int | None]]
    ) -> list[tuple[str, int]]:
        """(Album, its songs now) for the filled albums with more songs than Shijhon's
        records give them - the owned songs the fill linked and its placeholders - from the
        background check's list (``counts``): a file of the owner's may have joined one,
        for a track it has a stand-in of. One read of the database, no request. Each album
        once for a number of songs; one whose stand-in stayed, a day later again."""
        rows = await self.store.fetchall(
            "SELECT r.owned_album_id AS album_id,"
            " (SELECT count(*) FROM placeholders p WHERE p.release_ref = r.ref)"
            " + (SELECT count(DISTINCT l.song_id) FROM track_links l"
            "    WHERE l.release_ref = r.ref AND l.owned = 1) AS songs"
            " FROM releases r WHERE r.owned_album_id IS NOT NULL AND r.removing_at IS NULL"
            " AND EXISTS (SELECT 1 FROM placeholders p WHERE p.release_ref = r.ref)"
        )
        expected: dict[str, int] = {}
        for row in rows:
            album = str(row["album_id"])
            expected[album] = expected.get(album, 0) + int(row["songs"])
        now = self.clock()
        due = []
        for album_id, songs, _ in counts:
            want = expected.get(album_id)
            if want is None or songs <= want:
                self._stand_ins.pop(album_id, None)
                continue
            seen = self._stand_ins.get(album_id)
            recent = seen is not None and (seen[2] or now - seen[1] < STAND_IN_RETRY)
            if seen is not None and seen[0] == songs and recent:
                continue
            due.append((album_id, songs))
        return due

    async def owned_stand_ins(self, album_id: str, *, songs: int | None = None) -> int:
        """Take out the stand-ins of a filled album whose tracks the owner now has in it:
        an owned song the fill did not link that is the recording of one of its
        placeholders - the owned file that backs it, else by the matcher's rule
        (``recording_on``), one to one. Only that placeholder goes, by the cleanup's
        removal of one song (``stand_ins_out``: what a person chose for it keeps it); the
        rest of the fill, its record and the album's match stay, the owned song becomes
        the release's song of that track, and the stand-in's ID is retired
        (``replacements.py``: a use of it is answered "not found"). ``songs``: the album's
        number of songs, as ``stand_ins_due`` saw it. Returns how many went."""
        group = await self._group_key(album_id)
        async with self._locks.hold(group), self._locks.hold(album_id):
            removed, settled = await self._owned_stand_ins_held(album_id)
        if songs is not None:  # (Navidrome's count keeps a song taken out, as missing)
            self._stand_ins[album_id] = (songs, self.clock(), settled)
        return removed

    async def _owned_stand_ins_held(self, album_id: str) -> tuple[int, bool]:
        """(How many stand-ins went, whether nothing stayed that may go later.)"""
        row = await self._row(album_id)
        filling = await self.store.fetchall(
            "SELECT ref, data FROM releases WHERE owned_album_id = ? AND removing_at IS NULL",
            [album_id],
        )
        # A filled album is known by its release, whatever catalog filled it (its match may
        # be another scope's); one that needs a look, or is being changed, is left alone.
        if (row is not None and row["outcome"] == "review") or len(filling) != 1:
            return 0, True
        ref = str(filling[0]["ref"])
        try:
            release = release_from_data(json.loads(filling[0]["data"]))
        except (ValueError, KeyError, TypeError):
            return 0, True
        owned = await self._owned(album_id)
        if owned is None:
            return 0, True
        linked = {
            str(r["song_id"])
            for r in await self.store.fetchall(
                "SELECT song_id FROM track_links WHERE release_ref = ? AND owned = 1", [ref]
            )
        }
        new = [song for song in owned.songs if song.id not in linked]
        free = {
            str(r["song_id"]): r
            for r in await self.store.fetchall(
                "SELECT * FROM placeholders WHERE release_ref = ? ORDER BY disc, track, song_id",
                [ref],
            )
        }
        found: list[tuple[Any, OwnedSong]] = []
        # The owned file that backs a placeholder was found strictly to be its recording.
        for song in new:
            backed = [p for p in free.values() if p["backing_song_id"] == song.id]
            if len(backed) == 1:
                found.append((backed[0], song))
                del free[str(backed[0]["song_id"])]
        paired = {song.id for _, song in found}
        for song in new:
            if song.id in paired:
                continue
            tracks = {str(r["track_ref"]): r for r in free.values()}
            track = recording_on(
                song,
                [_placed_track(r, release.ref) for r in free.values()],
                owned=owned,
                release=release,
            )
            if track is not None:
                placeholder = tracks[str(track.ref)]
                found.append((placeholder, song))
                del free[str(placeholder["song_id"])]
        removed, settled = 0, True
        name = _named(owned)
        for placeholder, song in found:
            song_id, title = str(placeholder["song_id"]), str(placeholder["title"])
            if self.stand_ins_out is None:
                log.info("%s: the stand-in of %s stays: nothing here takes it out", name, title)
                settled = False
                continue

            async def also(conn: aiosqlite.Connection, song_id: str = song_id) -> None:
                """With the stand-in's rows, in one transaction: its ID retired, and the
                album's owned songs counted with the owner's file."""
                await conn.execute(
                    "INSERT OR REPLACE INTO replaced_songs (song_id, album_id, release_ref,"
                    " replaced_at) VALUES (?, ?, ?, ?)",
                    [song_id, album_id, ref, self.clock()],
                )
                await conn.execute(
                    "UPDATE album_matches SET owned_songs = owned_songs + 1"
                    " WHERE album_id = ? AND scope = ? AND outcome = 'filled'",
                    [album_id, self.scope],
                )

            try:
                async with self.replacements.under_way(album_id, [song_id]):
                    try:
                        taken = await self.stand_ins_out(song_id, song.id, also)
                    finally:
                        with anyio.CancelScope(shield=True):
                            await self.replacements.recorded(album_id)
            except (MaterializeError, NavidromeError, NotFresh) as exc:
                reason = getattr(exc, "reason", None) or str(exc) or type(exc).__name__
                log.warning("%s: the stand-in of %s stays for now: %s", name, title, reason)
                settled = False
                continue
            if taken.removed:
                removed += 1
                log.info("%s: the stand-in of %s went: the album has the owner's own file of"
                         " it", name, title)  # fmt: skip
            elif taken.kept or taken.refused:
                why = ", ".join(taken.kept) or taken.refused
                log.info("%s: the stand-in of %s stays: %s", name, title, why)
                settled = False
        return removed, settled

    async def check_again(
        self, album_id: str, *, matcher: Matcher | None = None, expected: str | None = None
    ) -> Decision | None:
        """Match the album again now (an administrator's Check again): one without a match,
        one whose match failed, or one that needs a look - never one that is filled, shown
        complete, complete, or left with its own songs (``complete_again``). Adds no files:
        an album a release completes is shown complete. None: it could not be matched now
        (the catalog rests, Navidrome did not answer); its match stays as it was.
        ``ChoiceRefused``: the album is not such an album (now)."""
        return await self._again(album_id, ("none", "failed", "review"), matcher, expected)

    async def complete_again(
        self, album_id: str, *, matcher: Matcher | None = None, expected: str | None = None
    ) -> Decision | None:
        """Undo Don't complete: the album is matched again now, as Check again does."""
        return await self._again(album_id, ("kept",), matcher, expected)

    async def _again(
        self,
        album_id: str,
        outcomes: tuple[str, ...],
        matcher: Matcher | None,
        expected: str | None,
    ) -> Decision | None:
        group = await self._group_key(album_id)
        async with self._locks.hold(group), self._locks.hold(album_id), AsyncExitStack() as members:
            await self._expect(album_id, expected)
            row = await self._row(album_id)
            if row is None or row["outcome"] not in outcomes:
                raise ChoiceRefused("its match has changed")
            if await self._filled(album_id):
                if row["outcome"] != "review" or row["reason"] != FILES_CHANGED:
                    raise ChoiceRefused("its match has changed")
                # Songs were added: its own files are looked at against them again, nothing
                # is matched or added.
                ref = str(row["release_ref"] or "")
                changed = await self.files_changed(album_id, ref)
                await self._note_files_held(album_id, ref, changed)
                return Decision("review" if changed else "filled", FILES_CHANGED if changed else "")
            if self.resting:
                return None
            return await self._fill_held(
                album_id, members=members, group=group, matcher=matcher, recheck=True
            )

    async def _owned(self, album_id: str) -> OwnedAlbum | None:
        try:
            album = await self.navidrome.album(album_id)
        except NavidromeError as exc:
            if exc.code == 70:  # e.g. a client's stale album ID
                log.debug("album %s is not in Navidrome: left alone", album_id)
                return None
            raise
        owned = await self.engine.owned_album(album_id)
        if not owned.songs:
            return None
        status = album.get("explicitStatus")
        version = str(album.get("version") or "").lower()
        clean = True if status == "clean" or version == "clean" else False if status else None
        year = album.get("year")
        return OwnedAlbum(
            id=album_id,
            title=str(album.get("name") or ""),
            artist=str(album.get("artist") or album.get("displayArtist") or ""),
            year=year if isinstance(year, int) and year > 0 else None,
            songs=tuple(_owned_song(s) for s in owned.songs),
            clean=clean,
        )

    async def _record(
        self,
        album_id: str,
        decision: Decision,
        owned: OwnedAlbum | None,
        *,
        conn: aiosqlite.Connection | None = None,
        begun: bool = False,
    ) -> None:
        """The album's match, written - or, with ``conn``, as a statement of the caller's
        transaction. ``begun``: the decision records a write already begun (a fill, or its
        failure): it is recorded whatever the task's decision guards say
        (``guard_decisions``), and so is a statement of a caller's transaction, which
        belongs to a write under way. An album shown complete keeps its release as its
        plan."""
        if not begun and conn is None:
            await self._decidable()
        self._any_shown = None  # asked again at the next list
        plan: str | None = None
        if decision.outcome == "deferred" and owned is not None:
            data: dict[str, Any] = {"owned": _fingerprint(owned)}
            if decision.release is not None:
                data["release"] = release_data(decision.release)
                data["links"] = {str(k): v for k, v in decision.links.items()}
                data["backing"] = {str(k): v for k, v in decision.backing.items()}
                data["evidence"] = _evidence(owned, decision.links)
                if decision.shares:
                    data["shares"] = True
            plan = json.dumps(data)
        execute = self.store.execute if conn is None else conn.execute
        await execute(
            "INSERT INTO album_matches (album_id, scope, outcome, release_ref, reason,"
            " candidates, attempts, checked_at, plan, title, artist, owned_songs,"
            " release_tracks, picked, match_revision, owned_fingerprint) VALUES"
            " (?, ?, ?, ?, ?, ?, CASE WHEN ? = 'failed' THEN 1 ELSE 0 END, ?, ?, ?, ?, ?, ?,"
            " ?, ?, ?) ON CONFLICT (album_id, scope) DO UPDATE SET outcome = excluded.outcome,"
            # A failure keeps the release and plan the album had (it is still shown with
            # them after the wait, and their songs never become a catalog copy).
            " release_ref = CASE WHEN excluded.outcome = 'failed'"
            " THEN COALESCE(excluded.release_ref, album_matches.release_ref)"
            " ELSE excluded.release_ref END,"
            " reason = excluded.reason,"
            " candidates = excluded.candidates, checked_at = excluded.checked_at,"
            " plan = CASE WHEN excluded.outcome = 'failed' THEN album_matches.plan"
            " ELSE excluded.plan END,"
            " picked = CASE WHEN excluded.outcome = 'failed' THEN album_matches.picked"
            " ELSE excluded.picked END,"
            " title = COALESCE(NULLIF(excluded.title, ''), album_matches.title),"
            " artist = COALESCE(NULLIF(excluded.artist, ''), album_matches.artist),"
            " owned_songs = excluded.owned_songs, release_tracks = excluded.release_tracks,"
            " match_revision = CASE WHEN excluded.outcome = 'failed'"
            " THEN album_matches.match_revision ELSE excluded.match_revision END,"
            " owned_fingerprint = CASE WHEN excluded.outcome = 'failed'"
            " THEN album_matches.owned_fingerprint ELSE excluded.owned_fingerprint END,"
            " attempts = CASE WHEN excluded.outcome = 'failed'"
            " THEN album_matches.attempts + 1 ELSE 0 END",
            [
                album_id,
                self.scope,
                decision.outcome,
                decision.release_ref,
                decision.reason,
                ",".join(decision.candidates),
                decision.outcome,
                self.clock(),
                plan,
                owned.title if owned is not None else "",
                owned.artist if owned is not None else "",
                _owned_count(decision, owned),
                decision.tracks,
                decision.picked if decision.outcome in ("filled", "deferred") else "",
                MATCH_REVISION,
                owned_fingerprint(owned) if owned is not None else None,
            ],
        )


def _owned_count(decision: Decision, owned: OwnedAlbum | None) -> int:
    """The owned songs a match row notes: the release's tracks the owner has (its parts'
    too) for fills and albums shown complete, else the album's."""
    if decision.outcome in ("filled", "deferred") and decision.release is not None:
        return decision.owned
    return len(owned.songs) if owned is not None else 0


def _has_plan(row: Any) -> bool:
    """A match row whose saved plan a view shows, and first use fills: an album shown
    complete."""
    return bool(row["plan"]) and row["outcome"] == "deferred"


def _failure(exc: BaseException, release_ref: str | None) -> Decision | None:
    """A write that Navidrome kept apart from the album (its scan made the added songs an
    album of their own, or put them into another; the engine undid it): the album needs a
    look, never another try by itself. None: an ordinary failure."""
    reason = getattr(exc, "reason", None) or ""
    if isinstance(exc, MaterializeError) and any(w in reason for w in _SPLIT_WORDS):
        return Decision("review", SPLIT, release_ref=release_ref)
    return None


def _shown(plan: str) -> Shown | None:
    """A saved plan as list entries count the album (None: unreadable, or nothing to add)."""
    try:
        data = json.loads(plan)
        release = release_from_data(data["release"])
        links = {CatalogRef.parse(k): str(v) for k, v in data.get("links", {}).items()}
    except (ValueError, KeyError, TypeError):
        return None
    missing = tuple(t.duration_ms for t in release.tracks if t.ref not in links)
    songs = frozenset(links.values())
    return Shown(len(songs), missing, songs) if missing else None


def _printable(text: str) -> str:
    """A client-given value fit for one log line."""
    return "".join(ch if ch.isprintable() else "?" for ch in text[:64])


def _placed_track(row: Any, album: CatalogRef) -> CatalogTrack:
    """A track as a removed fill's record of its placeholder keeps it."""
    return CatalogTrack(
        ref=CatalogRef.parse(str(row["track_ref"])),
        title=str(row["title"]),
        artist=str(row["artist"]),
        duration_ms=int(row["duration_ms"]),
        disc=int(row["disc"]),
        number=int(row["track"]),
        isrc=row["isrc"] or None,
        album=album,
    )


def _named(owned: OwnedAlbum) -> str:
    """An album as log lines and the Library page name it: artist - title."""
    return f"{owned.artist or '?'} - {owned.title}"


def _closeness(title: str, release_title: str) -> int:
    """How closely an owned album's title names the release: exactly, or apart from
    edition words."""
    return (
        2
        if fold(title) == fold(release_title)
        else int(title_key(title) == title_key(release_title))
    )


def _fingerprint(owned: OwnedAlbum) -> list[list[Any]]:
    """The owned songs as a plan saw them (JSON-ready, in a stable order)."""
    return sorted(
        [s.id, s.disc, s.number, s.title, s.duration_ms, s.track_total, s.disc_total]
        for s in owned.songs
    )


def _release_identity(release: CatalogRelease) -> dict[str, Any]:
    """The approved release contents; artwork locations do not identify recordings."""
    data = release_data(release)
    data.pop("artwork_template", None)
    for name in CREDIT_FIELDS:  # (they credit the release: no part of what it holds)
        data.pop(name, None)
    for track in data["tracks"]:
        track.pop("artwork_template", None)
    return data


def _isrc_conflict(
    owned: OwnedAlbum, release: CatalogRelease, links: dict[CatalogRef, str]
) -> bool:
    """Whether a linked owned song and its catalog track both have ISRCs, none shared."""
    songs = {song.id: song for song in owned.songs}
    for track in release.tracks:
        song = songs.get(links.get(track.ref, ""))
        code = "".join(ch for ch in track.isrc or "" if ch.isalnum()).upper()
        if song is not None and code and song.isrcs and code not in song.isrcs:
            return True
    return False


def album_facts(owned: OwnedAlbum) -> Album:
    """The owned album as the shared same-album rule compares it."""
    return Album(
        owned.title,
        owned.artist,
        owned.year,
        tuple(
            Song(s.title, s.artist, s.duration_ms, s.disc, s.number, s.isrcs) for s in owned.songs
        ),
    )


def release_facts(release: CatalogRelease) -> Album:
    """The release as the shared same-album rule compares it, named as Navidrome names
    the album Shijhon adds for it ("Title (Clean)" for a clean edition)."""
    name = f"{release.title} (Clean)" if release.clean else release.title
    return Album(
        name,
        release.artist,
        release.year,
        tuple(
            Song(
                t.title,
                t.artist,
                t.duration_ms,
                t.disc,
                t.number,
                (t.isrc,) if t.isrc else (),
                clean=True if t.clean else False if t.explicit else None,
            )
            for t in release.tracks
        ),
    )


def _every_track(owned: OwnedAlbum, release: CatalogRelease) -> dict[CatalogRef, str] | None:
    """Catalog track -> owned song when the owned songs are every track of the release,
    each its own (``confirm``), else None."""
    links = confirm(owned, release)
    if links is None or not release.tracks or len(links) != len(release.tracks):
        return None
    return links


def joined_links(owned: OwnedAlbum, release: CatalogRelease) -> dict[CatalogRef, str]:
    """Catalog track -> owned song for the release's songs the owned album already has
    (``matching/albums.pairs``: unambiguous, one to one); the others are added."""
    found = pairs(release_facts(release).songs, album_facts(owned).songs)
    return {release.tracks[i].ref: owned.songs[j].id for i, j in found.items()}


def _album_picture(first: Path) -> bytes | None:
    """A cover, folder or front picture in the folder of ``first`` (letter case aside, in
    that order), else the picture in that file; at most ``covers.MAX_IMAGE`` bytes."""
    try:
        entries = sorted(first.parent.iterdir())
    except OSError:
        entries = []
    for stem in _COVER_NAMES:
        for entry in entries:
            if (
                entry.stem.lower() == stem
                and entry.suffix.lower() in _PICTURE_SUFFIXES
                and entry.is_file()
                and entry.stat().st_size <= covers.MAX_IMAGE
            ):
                return entry.read_bytes()
    try:
        audio = mutagen.File(first)
    except mutagen.MutagenError:
        return None
    if audio is None:
        return None
    pictures = getattr(audio, "pictures", None)  # FLAC, Ogg
    if pictures:
        return bytes(pictures[0].data)
    tags = audio.tags
    if tags is None:
        return None
    if isinstance(tags, dict) or hasattr(tags, "get"):
        covr = tags.get("covr")  # MP4
        if covr:
            return bytes(covr[0])
    getall = getattr(tags, "getall", None)  # ID3
    if getall is not None:
        frames = getall("APIC")
        if frames:
            return bytes(frames[0].data)
    return None


def _would_group(entry: dict[str, Any], release: CatalogRelease, rule: AlbumRule) -> bool:
    """Whether Navidrome could put the release's placeholders, added as an album of its
    own, into this album of its title and artist (the caller compared those, edition
    words aside), under the library's album ``rule`` (``matching/grouping.py``): the first
    of its fields with any value counts. Placeholders carry no MusicBrainz album ID, the
    version "Clean" only for a clean edition, and the release's date; Navidrome compares
    the album artist and album tags as ``_identity`` makes them (letter case, Unicode
    quotation marks and dashes aside; spacing and other punctuation counted). An
    attribute the album entry does not show counts as the same. In doubt: yes."""
    if rule.by_folder:
        return False  # placeholders are kept in a folder of their own
    name, version = str(entry.get("name") or ""), str(entry.get("version") or "")
    if version and name.lower().endswith(f" ({version.lower()})"):
        name = name[: -len(version) - 3]  # Navidrome names a versioned album "Title (Clean)"
    mbid = bool(entry.get("musicBrainzId"))
    date, wanted = entry.get("releaseDate"), _date_parts(release.release_date)

    def ours(attr: str) -> bool:  # whether the placeholders have a value for it
        if attr == "musicbrainz_albumid":
            return False
        if attr == "albumversion":
            return release.clean
        if attr == "releasedate":
            return bool(release.release_date)
        return True  # album, albumartistid (always), a tag the entry does not show

    def theirs(attr: str) -> bool:  # ... and the owned album
        if attr == "musicbrainz_albumid":
            return mbid
        if attr == "albumversion":
            return bool(version)
        if attr == "releasedate":
            return not isinstance(date, dict) or bool(date)
        return True

    def same(attr: str) -> bool:
        if attr == "musicbrainz_albumid":
            return not mbid
        if attr == "album":
            # another album tag ("Title (Deluxe Edition)"): a separate album
            return _identity(name) == _identity(release.title)
        if attr == "albumartistid":
            # another album artist: "Tide Paper" and "TidePaper" are two artists
            return not release.artist.strip() or (
                _identity(entry.get("artist")) == _identity(release.artist)
            )
        if attr == "albumversion":
            return fold(version) == ("clean" if release.clean else "")
        if attr == "releasedate":
            return not isinstance(date, dict) or wanted is None or date == wanted
        return True

    for attributes in rule.fields:
        mine = "albumartistid" in attributes or any(ours(a) for a in attributes)
        other = "albumartistid" in attributes or any(theirs(a) for a in attributes)
        if mine != other:
            return False  # the two get their IDs from different fields
        if mine:
            return all(same(a) for a in attributes)
    return True


# Navidrome's str.Clear: the quotation marks and dashes it makes plain.
_CLEAR = str.maketrans(
    dict.fromkeys("\u2018\u2019\u201b\u2032", "'")
    | dict.fromkeys(
        "\uff02\u3003\u02ee\u05f2\u1cd3\u2033\u2036\u02f6\u02ba\u201c\u201d\u02dd\u201f", '"'
    )
    | dict.fromkeys("\u2010\u2013\u2014\u2212\u2015", "-")
)


def _identity(tag: Any) -> str:
    """An album or album artist tag as Navidrome's album identity compares it:
    str.Clear(strings.ToLower(tag)) - lower case rune by rune (no final-sigma context:
    each character alone), the quotation marks and dashes above made plain. Spaces at
    either end aside (in doubt: the same)."""
    lowered = "".join(ch.lower()[:1] or ch for ch in str(tag or ""))
    return lowered.translate(_CLEAR).strip()


def _evidence(owned: OwnedAlbum, links: dict[CatalogRef, str]) -> dict[str, list[str]]:
    """The recordings a plan saw: each linked owned song's ISRCs (its length is in the
    plan's owned fingerprint)."""
    songs = {song.id: song for song in owned.songs}
    return {sid: list(songs[sid].isrcs) for sid in links.values() if sid in songs}


def _replaced(owned: OwnedAlbum, links: dict[CatalogRef, str], evidence: dict[str, Any]) -> bool:
    """Whether a linked owned song's known ISRCs were replaced by others: another
    recording, whatever the catalog knows. Also when the plan did not see the song."""
    songs = {song.id: song for song in owned.songs}
    for sid in links.values():
        before, song = evidence.get(sid), songs.get(sid)
        if not isinstance(before, list) or song is None:
            return True
        if before and song.isrcs and not set(before) & set(song.isrcs):
            return True
    return False


def _date_parts(date: str | None) -> dict[str, int] | None:
    """A release date as Navidrome describes an album's (year, month, day; {}: none).
    None: a date it may read otherwise."""
    if not date:
        return {}
    parts = date.split("-")
    if len(parts) > 3 or not all(part.isdigit() for part in parts):
        return None
    return dict(zip(("year", "month", "day"), map(int, parts), strict=False))


def _owned_song(song: dict[str, Any]) -> OwnedSong:
    """A native (Navidrome API) song record of an owned file."""
    tags = song.get("tags") if isinstance(song.get("tags"), dict) else {}
    value = (tags or {}).get("isrc") or []
    values = value if isinstance(value, list) else [value]
    return OwnedSong(
        id=str(song["id"]),
        title=str(song.get("title") or ""),
        artist=str(song.get("artist") or ""),
        disc=int(song.get("discNumber") or 1),
        disc_tagged=int(song.get("discNumber") or 0) > 0,
        number=int(song.get("trackNumber") or 0),
        duration_ms=int(float(song.get("duration") or 0) * 1000),
        # "ZZ-SHJ-00-00146" and "ZZSHJ0000146" are one ISRC.
        isrcs=tuple(
            code
            for v in values
            if isinstance(v, str) and (code := "".join(ch for ch in v if ch.isalnum()).upper())
        ),
        # Navidrome keeps these album-level tags (also from "3/12" track numbers).
        track_total=_count(tags or {}, "tracktotal"),
        disc_total=_count(tags or {}, "disctotal"),
    )


def _count(tags: dict[str, Any], key: str) -> int | None:
    value = tags.get(key)
    first = value[0] if isinstance(value, list) and value else value
    try:
        number = int(str(first).strip())
    except ValueError:
        return None
    return number if number > 0 else None

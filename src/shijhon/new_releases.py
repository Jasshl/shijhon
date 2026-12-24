"""New releases of the artists an account follows (each person's own choice, off until
they turn it on on the dashboard's New releases page).

**Who is followed.** The artists of the account's taste profile (``taste/profile.py``) whose
affinity is at least ``FOLLOW_MIN`` (the ``MIN_FOLLOWED`` strongest when fewer reach it),
besides those the person set to Always follow; Stop following always wins. A hidden
artist, or one rated one star while rating steering is on, is not followed automatically.
"Various Artists" and the like are no artists. The check computes the profile first when
it is not recent, reading Navidrome as the account with the sign-in its dashboard saved.

**The check.** Once a day for each account that turned it on (and right after it does, or
after it set an artist to Always follow), in the background, one account at a time. For
each followed artist it takes the artist's releases as the artist's page shows them: the
saved discography when it was fetched within the last ``FRESH_SECONDS``, else the
catalog's (``CatalogAdditions.discography``: the artist of that name, among several the one
whose releases share the most titles with the library's), asked at the background pace the
library pass shares, as background work, and saved as that page's discography. That is a
search and one list of releases for an artist (up to three lists when several artists share
the name). At most ``[catalog] new_releases_artists_per_day`` artists are asked about in one
check, the strongest first (one set to Always follow as at least ``ALWAYS_AFFINITY``);
artists not looked at for a week go ahead of them for at most a quarter of those
(``STALE_SHARE``), so that none waits for ever. A catalog that fails or rests ends the
check: what was saved stays, and the check is tried again in an hour.

**What is new.** Of an artist's releases, those the artist's page would add to the library's
(one card per album by the edition rules, none for an album the library has) that were
released within the last ``[catalog] new_releases_days`` (30) days. A date needs a month:
one without a day counts as the first of its month, a year alone is not told and is never
new. Releases dated ahead are kept and show from their day on. A release that is in the
library is kept too: the newest list decides by the account's own selection whether it
stands for the library's copy (``views/newest.py``).

**The order.** The check ranks every saved release (``taste/releases.py``: affinity x role
x version x freshness, repeat damping) and keeps its score and a one-line reason, ranked
again when the person changes an artist's follow choice. Lists are read best first, in
the order the last ranking kept (a request computes nothing); the apps' newest list
starts with at most ``SHOWN_MAX`` of them with a score of at least ``SHOWN_MIN_SCORE`` and
at most ``SHOWN_PER_ARTIST`` through the same artist, counted after the releases the
library shows drop out; when fewer pass, the best ``MIN_SHOWN`` all the same.

**What is kept.** The followed artists, the releases found and their ranking, per account,
in Shijhon's database, and the person's Always follow and Stop following choices. Nothing
is written to the library. Turning it off removes the artists, releases and ranking (the
choices stay). Log lines carry counts, never an artist's or an account's name.
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import anyio

from shijhon.catalog.base import Catalog, CatalogError, PartialReleases
from shijhon.catalog.base import scope as catalog_scope
from shijhon.catalog.model import (
    CatalogRef,
    CatalogRelease,
    item_artist,
    release_data,
    release_from_data,
)
from shijhon.matching.normalize import artist_names, fold
from shijhon.navidrome.client import NavidromeError, NavidromeService
from shijhon.store import Store
from shijhon.taste import changes
from shijhon.taste.account import Account, NotSignedIn, Read, Unavailable, dicts, people
from shijhon.taste.profile import TasteProfiles
from shijhon.taste.releases import Ranked, candidate, rank
from shijhon.taste.steering import Hidden
from shijhon.taste.tuning import (
    ALWAYS_AFFINITY,
    FOLLOW_MIN,
    MIN_FOLLOWED,
    MIN_SHOWN,
    SHOWN_MAX,
    SHOWN_MIN_SCORE,
    SHOWN_PER_ARTIST,
    STALE_SHARE,
)
from shijhon.views.additions import CatalogAdditions, nobody
from shijhon.views.discographies import Discographies
from shijhon.views.ids import CatalogId, album_id
from shijhon.views.ids import artist_id as catalog_artist_id
from shijhon.views.shown import discography_artist

log = logging.getLogger(__name__)

__all__ = [
    "Account",
    "Followed",
    "NewReleases",
    "NotSignedIn",
    "Read",
    "Status",
    "Unavailable",
    "people",
    "released",
]

CHECK_SECONDS = 86400.0  # an account's artists are checked this often
RETRY_SECONDS = 3600.0  # after a check Navidrome or the catalog ended
FIRST_SECONDS = 120.0  # after a start: startup work and the first requests go first
LOOK_SECONDS = 600.0  # how often the accounts due are looked for
FRESH_SECONDS = 20 * 3600.0  # a discography saved this recently is not asked for again
STALE_SECONDS = 7 * 86400.0  # an artist not looked at for this long goes ahead (a share)
FAILURES_IN_A_ROW = 3  # end a check: Navidrome or the catalog is down
NOT_FOUND = 70  # Navidrome's error code for an item it does not have
# An artist set to Always follow ranks at least as one with this affinity (as favoriting
# the artist adds): a fresh release they lead passes the newest list's minimum.
MODES = ("auto", "always", "never")


@dataclass(frozen=True)
class _List:
    day: date
    releases: tuple[CatalogRelease, ...]  # best first
    names: dict[CatalogRef, str]
    ranking: dict[str, Ranked]
    artists: dict[CatalogRef, set[str]]  # every followed artist behind a shared release

    def visible(self, hidden: Hidden) -> tuple[CatalogRelease, ...]:
        """A hide or a one-star rating applies even to Always follow. Keep the saved
        ranking intact so that Undo works immediately too."""
        if not (hidden.albums or hidden.artists or hidden.artist_names):
            return self.releases
        return tuple(
            r
            for r in self.releases
            if album_id(r.ref) not in hidden.albums
            and hidden.artists.isdisjoint(self.artists[r.ref])
            and (
                not hidden.artist_names
                or (
                    hidden.artist_names.isdisjoint(artist_names(r.artist))
                    and hidden.artist_names.isdisjoint(map(fold, r.artists))
                )
            )
        )


class _TurnedOff(Exception):
    """The account turned the feature off while it was being checked."""


@dataclass(frozen=True)
class Followed:
    artist_id: str  # Navidrome's
    name: str
    favorite: bool  # any of the artist's songs or albums, or the artist, is favorited
    played: bool  # the person played them
    affinity: float = 0.0
    reason: str = ""
    always: bool = False  # set to Always follow


@dataclass(frozen=True)
class Status:
    enabled: bool
    checked_at: float | None = None  # the last check that finished
    state: str = ""  # why the last one did not: "sign_in", "unavailable"
    artists: int = 0
    checking: bool = False


def released(text: str | None) -> date | None:
    """A catalog date as a day: one without a day is the first of its month; a year
    alone, or anything unreadable, is none."""
    parts = (text or "").split("-")
    if len(parts) < 2 or not all(p.isdigit() for p in parts[:3]):
        return None
    try:
        return date(int(parts[0]), int(parts[1]), int(parts[2]) if len(parts) > 2 else 1)
    except ValueError:
        return None


class NewReleases:
    def __init__(
        self,
        store: Store,
        navidrome: NavidromeService,
        catalog: Catalog | None,
        additions: CatalogAdditions,
        discographies: Discographies,
        account: Account,
        *,
        taste: TasteProfiles,
        days: int = 30,
        artists_per_day: int = 150,
        stopping: Callable[[], bool] = lambda: False,
        clock: Callable[[], float] = time.time,
        today: Callable[[], date] = date.today,
    ) -> None:
        self.store = store
        self.navidrome = navidrome
        self.catalog = catalog  # at the background pace
        self.additions = additions
        self.discographies = discographies
        self.account = account
        self.taste = taste
        taste.steering.follows_changed = self._follows_changed
        self._days = days
        self.artists_per_day = artists_per_day
        self.stopping = stopping
        self.clock = clock
        self.today = today
        self._wake = anyio.Event()
        # The accounts that turned it on, by their names as apps' requests give them
        # (compared without case, as Navidrome compares them).
        self._accounts: dict[str, str] = {}
        self._checking: set[str] = set()
        self._check_again: set[str] = set()
        self._scoring: dict[str, object] = {}
        # Each account's list as last read, for the day it was read on, best first: the
        # releases, the names of the catalog artists its followed artists' releases were
        # listed for (``names``), and each release's ranking by its ref (``ranking``).
        self._lists: dict[str, _List] = {}
        self.checks = 0  # observable in tests: checks that read an account's artists
        # Of an account's saved releases (and its name), those its library does not show
        # it (``views.newest.NewestReleases.missing``); without it, all of them.
        self.missing: (
            Callable[[tuple[CatalogRelease, ...], str], Awaitable[list[CatalogRelease]]] | None
        ) = None

    @property
    def days(self) -> int:
        return self._days

    @days.setter
    def days(self, value: int) -> None:
        """The dashboard's setting, applied at once: the lists are read again."""
        self._days = value
        self._lists.clear()

    # --- who turned it on --------------------------------------------------------------

    @property
    def available(self) -> bool:
        """Whether accounts can turn it on: a catalog is in use and the window is not 0."""
        return self.catalog is not None and self.days > 0

    async def load(self) -> None:
        """The accounts that turned it on (once, at startup)."""
        rows = await self.store.fetchall("SELECT owner_id, username FROM new_release_accounts")
        self._accounts = {str(r["username"]).casefold(): str(r["owner_id"]) for r in rows}

    def account_of(self, username: str) -> str | None:
        """The account of that name that turned it on (its Navidrome user ID): no work for
        any other. The caller checks that the name is still that account's."""
        if not self._accounts:
            return None
        return self._accounts.get(username.casefold())

    async def turn_on(self, owner: str, username: str) -> None:
        """Turn it on for the account: its first check follows at once."""
        await self.store.execute(
            "INSERT INTO new_release_accounts (owner_id, username, enabled_at) VALUES (?, ?, ?)"
            " ON CONFLICT (owner_id) DO UPDATE SET username = excluded.username",
            [owner, username, self.clock()],
        )
        self._named(owner, username)
        self._wake.set()

    async def turn_off(self, owner: str) -> None:
        """Turn it off: the account's followed artists, releases and their ranking go (its
        Always follow and Stop following choices stay)."""
        async with self.store.transaction() as db:
            for table in (
                "new_releases",
                "new_release_scores",
                "new_release_artists",
                "new_release_accounts",
            ):
                await db.execute(f"DELETE FROM {table} WHERE owner_id = ?", [owner])  # noqa: S608
        self._accounts = {name: o for name, o in self._accounts.items() if o != owner}
        self._lists.pop(owner, None)
        self._scoring.pop(owner, None)

    def forgotten(self, owner: str) -> None:
        """An account the sweep removed (its rows already gone): nothing of it stays in
        memory."""
        self._accounts = {name: o for name, o in self._accounts.items() if o != owner}
        self._lists.pop(owner, None)
        self._scoring.pop(owner, None)

    async def seen(self, owner: str, username: str) -> None:
        """The account's current name, as its dashboard session has it (a renamed account
        keeps its list)."""
        if self._accounts.get(username.casefold()) == owner:
            return
        changed = await self.store.execute(
            "UPDATE new_release_accounts SET username = ? WHERE owner_id = ?", [username, owner]
        )
        if changed:
            self._named(owner, username)

    def _named(self, owner: str, username: str) -> None:
        self._accounts = {name: o for name, o in self._accounts.items() if o != owner}
        self._accounts[username.casefold()] = owner

    async def status(self, owner: str) -> Status:
        row = await self.store.fetchone(
            "SELECT a.checked_at, a.state, (SELECT COUNT(*) FROM new_release_artists f"
            " WHERE f.owner_id = a.owner_id) AS artists"
            " FROM new_release_accounts a WHERE a.owner_id = ?",
            [owner],
        )
        if row is None:
            return Status(False)
        return Status(
            True,
            float(row["checked_at"]) if row["checked_at"] is not None else None,
            str(row["state"]),
            int(row["artists"]),
            owner in self._checking,
        )

    async def artists(self, owner: str) -> list[Followed]:
        """The artists the account follows, as its last check read them, the strongest
        first."""
        rows = await self.store.fetchall(
            "SELECT a.artist_id, a.name, a.favorite, a.played, COALESCE(t.affinity, 0) AS affinity,"
            " COALESCE(t.reason, '') AS reason, f.mode = 'always' AS always"
            " FROM new_release_artists a LEFT JOIN taste_artists t"
            " ON t.owner_id = a.owner_id AND t.artist_id = a.artist_id"
            " LEFT JOIN new_release_follows f"
            " ON f.owner_id = a.owner_id AND f.artist_id = a.artist_id"
            " WHERE a.owner_id = ? ORDER BY always DESC, affinity DESC, a.name COLLATE NOCASE,"
            " a.artist_id",
            [owner],
        )
        return [
            Followed(
                str(r["artist_id"]),
                str(r["name"]),
                bool(r["favorite"]),
                bool(r["played"]),
                float(r["affinity"]),
                str(r["reason"]),
                bool(r["always"]),
            )
            for r in rows
            if r["always"] or r["affinity"] > 0 or not self.taste.steering.stopped(owner)
        ]

    # --- the person's own choices --------------------------------------------------------

    async def follows(self, owner: str) -> dict[str, tuple[str, str]]:
        """The artists the person set to Always follow or Stop following: by artist ID,
        (name, mode)."""
        rows = await self.store.fetchall(
            "SELECT artist_id, name, mode FROM new_release_follows WHERE owner_id = ?", [owner]
        )
        return {str(r["artist_id"]): (str(r["name"]), str(r["mode"])) for r in rows}

    async def follow(
        self, owner: str, artist_id: str, name: str, mode: str, *, source: str
    ) -> None:
        """Set an artist to Always follow, Stop following, or back to Automatic ('auto').
        Stop following takes the artist's releases out at once; Always follow brings the
        account's next check forward."""
        if mode not in MODES or source not in ("app", "dashboard", "agent"):
            raise ValueError("Choose Automatic, Always follow or Stop following.")
        if not artist_id or len(artist_id) > 300:
            raise ValueError("Choose an artist.")
        async with self.store.transaction() as db:
            await changes.personal(db, owner, ("follow", "artist", artist_id))
            await changes.follow(db, owner, artist_id, name, mode, source, self.clock())
        await self._follows_changed(owner)

    async def _follows_changed(self, owner: str) -> None:
        if owner in self._checking:
            self._check_again.add(owner)
        self._lists.pop(owner, None)
        self._scoring.pop(owner, None)
        self._wake.set()
        if self.catalog is not None and self.days > 0:
            await self._score(owner, catalog_scope(self.catalog))

    # --- the saved list ------------------------------------------------------------------

    async def _list(self, owner: str) -> _List:
        """The account's saved releases within the window, best first, each once, with
        their ranking: what its newest list starts with, before the library's own copies
        are told. A local read, kept for the day; nothing is asked of the catalog or
        Navidrome."""
        catalog = self.catalog
        today = self.today()
        if catalog is None or self.days <= 0:
            return _List(today, (), {}, {}, {})
        known = self._lists.get(owner)
        if known is not None and known.day == today:
            return known
        rows = await self.store.fetchall(
            "SELECT r.ref, r.artist_id, r.data, a.name, s.artist_id AS via, s.role, s.base,"
            " s.score, s.reason"
            " FROM new_releases r LEFT JOIN new_release_artists a"
            " ON a.owner_id = r.owner_id AND a.artist_id = r.artist_id"
            " LEFT JOIN new_release_scores s ON s.owner_id = r.owner_id AND s.ref = r.ref"
            " WHERE r.owner_id = ? AND r.scope = ? ORDER BY r.found_at, r.artist_id",
            [owner, catalog_scope(catalog)],
        )
        first = today - timedelta(days=self.days)
        found: dict[str, tuple[date, CatalogRelease]] = {}
        scores: list[Ranked] = []
        by_artist: dict[str, list[CatalogRelease]] = {}
        artists: dict[CatalogRef, set[str]] = {}
        stopped = self.taste.steering.stopped(owner)
        for row in rows:
            if stopped and not row["via"]:
                continue  # never suggest a saved release based on pre-pause listening
            try:
                release = release_from_data(json.loads(row["data"]))
            except Exception as exc:  # written by another version, or damaged
                log.info("a saved new release unreadable: %s", type(exc).__name__)
                continue
            by_artist.setdefault(str(row["name"] or ""), []).append(release)
            ids = artists.setdefault(release.ref, set())
            ids.add(str(row["artist_id"]))
            ref = str(row["ref"])
            if ref in found:
                continue
            day = released(release.release_date)
            if day is not None and first <= day <= today:
                found[ref] = (day, release)
                ids.update(catalog_artist_id(credit) for credit in release.artist_refs)
                if not release.artist_refs or len(release.artist_refs) != len(release.artists):
                    ids.update(
                        catalog_artist_id(item_artist(release.ref, "a", index))
                        for index in range(max(1, len(release.artists)))
                    )
                scores.append(
                    Ranked(
                        ref,
                        str(row["via"] or ""),
                        str(row["role"] or "unclear"),
                        float(row["base"] or 0.0),
                        float(row["score"] or 0.0),
                        str(row["reason"] or ""),
                    )
                )
        # As the check ranked them (ties: the newest first); one it has not ranked yet last.
        by_date = sorted(found, key=lambda r: (-found[r][0].toordinal(), fold(found[r][1].title)))
        position = {ref: n for n, ref in enumerate(by_date)}
        ranked = sorted(scores, key=lambda r: (-r.score, position[r.ref], r.ref))
        listed = _List(
            today,
            tuple(found[r.ref][1] for r in ranked),
            _listed_names(by_artist),
            {r.ref: r for r in ranked},
            artists,
        )
        if len(self._lists) > 1024:
            self._lists.clear()
        self._lists[owner] = listed
        return listed

    async def releases(self, owner: str) -> tuple[CatalogRelease, ...]:
        """The account's saved releases within the window, best first (``_list``)."""
        return (await self._list(owner)).visible(self.taste.steering.hidden_now(owner))

    async def ranking(self, owner: str) -> dict[str, Ranked]:
        """Each saved release's ranking for today, by its ref (a local read, as
        ``releases``)."""
        return (await self._list(owner)).ranking

    async def names(self, owner: str) -> dict[CatalogRef, str]:
        """The names of the catalog artists the account's saved releases were listed for:
        each followed artist's (``discography_artist``), for the artist references of their
        entries. A local read, as ``releases``."""
        return (await self._list(owner)).names

    async def listed(self, owner: str, username: str) -> list[CatalogRelease]:
        """The account's new releases as the dashboard and the agent tool show them: the
        saved ones its library does not show it, best first. ``username``: the account's
        name as Navidrome just gave it."""
        return await self._missing(await self._list(owner), owner, username)

    async def _missing(self, snapshot: _List, owner: str, username: str) -> list[CatalogRelease]:
        hidden = self.taste.steering.hidden_now(owner)
        saved = snapshot.visible(hidden)
        if not saved or self.missing is None:
            return list(saved)
        missing = await self.missing(saved, username)
        if self._lists.get(owner) is not snapshot:
            return []  # turned off, removed or rescored during the library lookup
        current = self.taste.steering.hidden_now(owner)
        if current != hidden:
            visible = {r.ref for r in snapshot.visible(current)}
            missing = [r for r in missing if r.ref in visible]
        return missing

    async def newest(self, owner: str, username: str) -> list[CatalogRelease]:
        """What the apps' newest list starts with: of ``listed``, at most ``SHOWN_MAX``
        releases with a score of at least ``SHOWN_MIN_SCORE``, at most ``SHOWN_PER_ARTIST``
        of them reached through the same artist, best first; when fewer pass the score, the
        best ``MIN_SHOWN`` (with the same limit per artist)."""
        # Keep the releases and scores from the same check across the library lookup.
        snapshot = await self._list(owner)
        listed = await self._missing(snapshot, owner, username)
        shown: list[CatalogRelease] = []
        per_artist: Counter[str] = Counter()
        for release in listed:  # already in descending score order
            found = snapshot.ranking.get(str(release.ref))
            if found is None or not found.artist_id:  # waiting for the first ranking
                continue
            if len(shown) >= MIN_SHOWN and found.score < SHOWN_MIN_SCORE:
                break
            if per_artist[found.artist_id] >= SHOWN_PER_ARTIST:
                continue
            per_artist[found.artist_id] += 1
            shown.append(release)
            if len(shown) >= SHOWN_MAX:
                break
        return shown

    # --- the check -----------------------------------------------------------------------

    async def run(self) -> None:
        """The background work: each account's check when it is due."""
        with anyio.move_on_after(FIRST_SECONDS):
            await self._wake.wait()
        while not self.stopping():
            self._wake = anyio.Event()
            if self.available:
                try:
                    await self.check_due()
                except Exception as exc:
                    log.warning("new releases: the check failed: %s", type(exc).__name__)
            with anyio.move_on_after(LOOK_SECONDS):
                await self._wake.wait()

    async def check_due(self) -> int:
        """Check every account that is due, one at a time; how many were."""
        rows = await self.store.fetchall(
            "SELECT owner_id FROM new_release_accounts WHERE next_at <= ? ORDER BY next_at",
            [self.clock()],
        )
        for row in rows:
            if self.stopping():
                break
            owner = str(row["owner_id"])
            try:
                await self.check(owner)
            except Exception as exc:  # this account later; the others are still checked
                log.warning("new releases: an account's check failed: %s", type(exc).__name__)
                await self._ended(owner, "unavailable", self.clock() + RETRY_SECONDS)
        return len(rows)

    async def check(self, owner: str) -> None:
        """One account's check: its followed artists read again, the catalog asked about
        those due, what is new saved."""
        catalog = self.catalog
        if catalog is None or self.days <= 0:
            return
        self._checking.add(owner)
        try:
            await self._check(owner, catalog)
        except _TurnedOff:
            pass
        finally:
            self._checking.discard(owner)
            self._lists.pop(owner, None)
            if owner in self._check_again:
                self._check_again.discard(owner)
                # The check may have advanced the due date after a new personal choice.
                await self.store.execute(
                    "UPDATE new_release_accounts SET next_at=0 WHERE owner_id=?", [owner]
                )
                self._wake.set()

    async def _check(self, owner: str, catalog: Catalog) -> None:
        started = self.clock()
        try:
            read = await self.account(owner)
            followed = await self._followed(owner, read)
        except NotSignedIn:
            log.info("new releases: an account's saved sign-in was not accepted; not checked")
            await self._ended(owner, "sign_in", started + CHECK_SECONDS)
            return
        except Exception as exc:  # Navidrome down, or an answer that cannot be read
            log.info("new releases: an account's artists not read: %s", type(exc).__name__)
            await self._ended(owner, "unavailable", started + RETRY_SECONDS)
            return
        self.checks += 1
        await self._keep_artists(owner, followed)
        rows = await self.store.fetchall(
            "SELECT a.artist_id, a.name, a.checked_at, COALESCE(t.affinity, 0) AS affinity,"
            " COALESCE(f.mode = 'always', 0) AS always FROM new_release_artists a"
            " LEFT JOIN taste_artists t ON t.owner_id = a.owner_id AND t.artist_id = a.artist_id"
            " LEFT JOIN new_release_follows f"
            " ON f.owner_id = a.owner_id AND f.artist_id = a.artist_id WHERE a.owner_id = ?",
            [owner],
        )
        order = check_order(
            [
                (
                    str(r["artist_id"]),
                    str(r["name"]),
                    max(float(r["affinity"]), ALWAYS_AFFINITY if r["always"] else 0.0),
                    r["checked_at"] is None or float(r["checked_at"]) < started - STALE_SECONDS,
                )
                for r in rows
            ],
            self.artists_per_day,
        )
        scope = catalog_scope(catalog)
        asked = looked = failures = 0
        state = ""
        for artist_id, name in order:
            if owner in self._check_again or self.stopping():
                return  # interrupted by a preference change or shutdown
            if asked >= self.artists_per_day:
                break  # the others at the next check
            try:
                asked += await self._artist(owner, artist_id, name, catalog)
                looked += 1
                failures = 0
            except CatalogError as exc:
                log.info("new releases: the catalog did not answer: %s", exc.reason)
                if exc.kind in ("unavailable", "rate_limited", "unauthorized"):
                    state = "unavailable"  # it fails or rests: what was saved stays
                    break
                failures += 1
            except _TurnedOff:
                raise
            except Exception as exc:
                log.info("new releases: an artist not checked: %s", type(exc).__name__)
                failures += 1
            if failures >= FAILURES_IN_A_ROW:
                state = "unavailable"
                break
        first = (self.today() - timedelta(days=self.days)).isoformat()
        async with self.store.transaction() as db:
            # What left the window, and what another catalog or region found.
            await db.execute(
                "DELETE FROM new_releases WHERE owner_id = ? AND (scope <> ? OR"
                " (length(release_date) >= 10 AND release_date < ?))",
                [owner, scope, first],
            )
        await self._score(owner, scope)
        saved = await self.store.fetchone(
            "SELECT COUNT(DISTINCT ref) AS n FROM new_releases WHERE owner_id = ?", [owner]
        )
        log.info(
            "new releases: an account's check looked at %d of %d followed artists"
            " (%d asked of the catalog)%s; %d releases saved",
            looked,
            len(rows),
            asked,
            "; ended early, tried again later" if state else "",
            int(saved["n"]) if saved is not None else 0,
        )
        await self._ended(
            owner, state, started + (RETRY_SECONDS if state else CHECK_SECONDS), finished=not state
        )

    async def _ended(
        self, owner: str, state: str, next_at: float, *, finished: bool = False
    ) -> None:
        await self.store.execute(
            "UPDATE new_release_accounts SET state = ?, next_at = ?,"
            " checked_at = CASE WHEN ? THEN ? ELSE checked_at END WHERE owner_id = ?",
            [state, next_at, int(finished), self.clock(), owner],
        )

    async def _followed(self, owner: str, read: Read) -> dict[str, Followed]:
        """The artists the account follows now: its profile (computed first when it is not
        recent, reading Navidrome as the account) and its own choices."""
        await self.taste.refresh(owner, read)
        choices = await self.follows(owner)
        hidden = await self.taste.steering.hidden(owner)
        found: dict[str, Followed] = {}
        profile = await self.taste.artists(owner)  # the strongest first
        # Followed by themselves: those at the minimum, or the strongest when too few are.
        candidates = [
            a
            for a in profile
            if a.affinity > 0
            and a.artist_id not in hidden.artists
            and fold(a.name) not in hidden.artist_names
            and not nobody(a.name)
            and choices.get(a.artist_id, ("", "auto"))[1] != "never"
        ]
        reached = [a for a in candidates if a.affinity >= FOLLOW_MIN]
        if len(reached) < MIN_FOLLOWED:
            reached = candidates[:MIN_FOLLOWED]
        automatic = {a.artist_id for a in reached}
        for artist in profile:
            mode = choices.get(artist.artist_id, ("", "auto"))[1]
            if mode == "never" or not (mode == "always" or artist.artist_id in automatic):
                continue
            found[artist.artist_id] = Followed(
                artist.artist_id,
                artist.name,
                artist.favorite or artist.favorites > 0 or artist.favorite_albums > 0,
                artist.play_count + artist.guest_count > 0,
                artist.affinity,
                artist.reason,
                mode == "always",
            )
        for ident, (name, mode) in choices.items():
            if mode == "always" and ident not in found:
                found[ident] = Followed(ident, name, False, False, 0.0, "", True)
        return found

    async def _score(self, owner: str, scope: str) -> None:
        """Rank every saved release the list shows today and keep the ranking
        (``taste/releases.py``): through each followed artist it was found for, the
        best."""
        # A newer ranking (for instance after Stop following) supersedes this one.
        ticket = self._scoring[owner] = object()
        stopped = self.taste.steering.stopped(owner)
        rows = await self.store.fetchall(
            "SELECT r.ref, r.artist_id, r.data, a.name, COALESCE(t.affinity, 0) AS affinity,"
            " COALESCE(t.reason, '') AS reason, f.mode = 'always' AS always"
            " FROM new_releases r LEFT JOIN new_release_artists a"
            " ON a.owner_id = r.owner_id AND a.artist_id = r.artist_id"
            " LEFT JOIN taste_artists t ON t.owner_id = r.owner_id AND t.artist_id = r.artist_id"
            " LEFT JOIN new_release_follows f"
            " ON f.owner_id = r.owner_id AND f.artist_id = r.artist_id"
            " WHERE r.owner_id = ? AND r.scope = ?",
            [owner, scope],
        )
        today = self.today()
        first = today - timedelta(days=self.days)
        days: dict[str, date] = {}
        candidates: list[Ranked] = []
        levels = await self.taste.steering.levels(owner)
        for row in rows:
            try:
                release = release_from_data(json.loads(row["data"]))
            except Exception as exc:  # written by another version, or damaged
                log.info("a saved new release unreadable: %s", type(exc).__name__)
                continue
            day = released(release.release_date)
            if day is None or not first <= day <= today:
                continue  # (one dated ahead is ranked by the check on or after its day)
            ref = str(row["ref"])
            days[ref] = day
            # Boost and Less affect the next ranking, without changing who the
            # person follows. Always follow retains its explicit minimum.
            value = levels.affinity(
                str(row["artist_id"]), str(row["name"] or ""), float(row["affinity"])
            )
            why = str(row["reason"])
            if not row["always"] and value <= 0:
                continue  # no remaining evidence, including after stopping learning
            if row["always"]:
                value = max(value, ALWAYS_AFFINITY)
                why = why or "you follow them always"
            candidates.append(
                candidate(
                    ref,
                    str(row["artist_id"]),
                    str(row["name"] or ""),
                    release.artist,
                    release.title,
                    value,
                    why,
                )
            )
        ranked = rank(candidates, days, today, self.days)
        async with self.store.transaction() as db:
            if self._scoring.get(owner) is not ticket:
                return
            del self._scoring[owner]
            if stopped != self.taste.steering.stopped(owner):
                return
            cursor = await db.execute(
                "SELECT 1 FROM new_release_accounts WHERE owner_id=?", [owner]
            )
            if await cursor.fetchone() is None:
                return  # turned off or removed since the score inputs were read
            await db.execute("DELETE FROM new_release_scores WHERE owner_id = ?", [owner])
            await db.executemany(
                "INSERT INTO new_release_scores"
                " (owner_id, ref, artist_id, role, base, score, reason, computed_on)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        owner,
                        r.ref,
                        r.artist_id,
                        r.role,
                        r.base,
                        r.score,
                        r.reason,
                        today.isoformat(),
                    )
                    for r in ranked
                ],
            )
        self._lists.pop(owner, None)

    async def _keep_artists(self, owner: str, followed: dict[str, Followed]) -> None:
        """The account's followed artists as just read: those no longer followed go, with
        their releases; the others keep when they were last looked at."""
        async with self.store.transaction() as db:
            await _still_on(db, owner)
            cursor = await db.execute(
                "SELECT artist_id FROM new_release_artists WHERE owner_id = ?", [owner]
            )
            stopped = await _stopped(db, owner)
            gone = [
                str(r[0])
                for r in await cursor.fetchall()
                if str(r[0]) not in followed or str(r[0]) in stopped
            ]
            for table in ("new_releases", "new_release_artists"):
                await db.executemany(
                    f"DELETE FROM {table} WHERE owner_id = ? AND artist_id = ?",  # noqa: S608
                    [(owner, ident) for ident in gone],
                )
            await db.executemany(
                "INSERT INTO new_release_artists (owner_id, artist_id, name, favorite, played)"
                " VALUES (?, ?, ?, ?, ?) ON CONFLICT (owner_id, artist_id) DO UPDATE SET"
                " name = excluded.name, favorite = excluded.favorite, played = excluded.played",
                [
                    (owner, f.artist_id, f.name, int(f.favorite), int(f.played))
                    for f in followed.values()
                    if f.artist_id not in stopped
                ],
            )

    async def _artist(self, owner: str, artist_id: str, name: str, catalog: Catalog) -> int:
        """One followed artist: its releases that are new, saved for the account. 1 when
        the catalog was asked, 0 when the saved discography was recent enough."""
        selected = CatalogId.parse(artist_id)
        owned: list[dict[str, Any]]
        if selected is not None:
            # An explicit catalog choice can precede the artist's first library song.
            if selected.kind != "ar" or selected.ref.catalog != catalog.key:
                await self._found(owner, artist_id, catalog, ())
                return 0
            owned = []
            key = f"{catalog_scope(catalog)}:artist:{selected.ref}"
        elif artist_id.startswith("name:"):
            # Tune may know a catalog credit before the artist is in the library.
            owned = []
            key = f"{catalog_scope(catalog)}:name:{fold(name)}"
        else:
            try:
                answer = await self.navidrome.subsonic("getArtist", [("id", artist_id)])
            except NavidromeError as exc:
                if exc.code != NOT_FOUND:
                    raise
                await self._found(owner, artist_id, catalog, ())  # an artist the library lost
                return 0
            entry = answer.get("artist")
            owned = dicts(entry.get("album") if isinstance(entry, dict) else None)
            key = f"{catalog_scope(catalog)}:name:{fold(name)}"
        fetched = await self.discographies.fetched_at(key)
        saved = None
        if fetched is not None and self.clock() - fetched < FRESH_SECONDS:
            saved = await self.discographies.get(key)
        asked = 0
        if saved is not None:
            releases: tuple[CatalogRelease, ...] = saved.releases
        else:
            asked = 1
            if selected is not None:
                releases = await catalog.artist_releases(selected.ref.id)
            else:
                releases = await self.additions.discography(catalog, name, owned)
            if isinstance(releases, PartialReleases):
                return asked  # a part of the list: looked at again at the next check
            await self.discographies.save(key, tuple(releases))
        first = self.today() - timedelta(days=self.days)

        def recent(release: CatalogRelease) -> bool:
            day = released(release.release_date)
            return day is not None and day >= first

        # As the artist's page adds them; and those of them the library has, which the
        # newest list tells from the account's own selection.
        missing = [r for r in await self.additions.not_in_library(releases, owned) if recent(r)]
        candidates = [r for r in releases if recent(r)]
        held = await self.additions.in_library([str(r.ref) for r in candidates])
        missing += [r for r in candidates if str(r.ref) in held]
        await self._found(owner, artist_id, catalog, missing)
        return asked

    async def _found(
        self, owner: str, artist_id: str, catalog: Catalog, releases: Sequence[CatalogRelease]
    ) -> None:
        """What a followed artist's check found replaces what it found before."""
        now = self.clock()
        scope = catalog_scope(catalog)
        async with self.store.transaction() as db:
            await _still_on(db, owner)
            if artist_id in await _stopped(db, owner):
                return  # set to Stop following while it was checked
            cursor = await db.execute(
                "SELECT ref, found_at FROM new_releases WHERE owner_id = ? AND artist_id = ?",
                [owner, artist_id],
            )
            before = {str(r[0]): float(r[1]) for r in await cursor.fetchall()}
            await db.execute(
                "DELETE FROM new_releases WHERE owner_id = ? AND artist_id = ?", [owner, artist_id]
            )
            await db.executemany(
                "INSERT OR REPLACE INTO new_releases"
                " (owner_id, artist_id, ref, scope, release_date, data, found_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        owner,
                        artist_id,
                        str(r.ref),
                        scope,
                        r.release_date or "",
                        json.dumps(release_data(r)),
                        before.get(str(r.ref), now),
                    )
                    for r in releases
                ],
            )
            await db.execute(
                "UPDATE new_release_artists SET checked_at = ?"
                " WHERE owner_id = ? AND artist_id = ?",
                [now, owner, artist_id],
            )


def _listed_names(by_artist: dict[str, list[CatalogRelease]]) -> dict[CatalogRef, str]:
    """The catalog artist each followed artist's saved releases list, by its item, named as
    the followed artist (the discography was of the catalog artist of that name). An item
    two followed artists' releases would name differently has no name."""
    names: dict[CatalogRef, str] = {}
    unclear: set[CatalogRef] = set()
    for name, releases in by_artist.items():
        found = discography_artist(name, releases) if name else None
        if found is None:
            continue
        if fold(names.setdefault(found.ref, name)) != fold(name):
            unclear.add(found.ref)
    return {ref: name for ref, name in names.items() if ref not in unclear}


def check_order(
    artists: Sequence[tuple[str, str, float, bool]], budget: int
) -> list[tuple[str, str]]:
    """The order a check looks at the followed artists in, from (ID, name, strength, not
    looked at for a week): the strongest first, those not looked at for a week ahead of
    them for at most ``STALE_SHARE`` of the day's ``budget``."""
    ordered = sorted(artists, key=lambda a: (-a[2], a[1], a[0]))
    ahead = [a for a in ordered if a[3]][: math.ceil(budget * STALE_SHARE)]
    first = {a[0] for a in ahead}
    return [(a[0], a[1]) for a in ahead + [a for a in ordered if a[0] not in first]]


async def _stopped(db: Any, owner: str) -> set[str]:
    cursor = await db.execute(
        "SELECT artist_id FROM new_release_follows WHERE owner_id = ? AND mode = 'never'", [owner]
    )
    return {str(r[0]) for r in await cursor.fetchall()}


async def _still_on(db: Any, owner: str) -> None:
    cursor = await db.execute("SELECT 1 FROM new_release_accounts WHERE owner_id = ?", [owner])
    if await cursor.fetchone() is None:
        raise _TurnedOff

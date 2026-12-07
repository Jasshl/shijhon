"""The background check: a paced pass over the whole library.

While completing albums is on, it goes through every album of the library, most recently
added first, and matches the ones without a match in the current catalog and region - one
album at a time, only when no opened or shown album is waiting (those come first) and not
while the catalog rests after failing, with its catalog requests at a pace of their own
(about one a second: three to four requests an album, once). Then it looks again every few
hours, for new albums only (and negatives and failures whose wait is over, and albums found
complete whose number of songs changed - or whose songs did, looked at a week later). When
Navidrome cannot be asked, the run stops without holding it against the albums and is tried again a
few minutes later.

Matching writes only to Shijhon's own database: an album a release completes is kept with
its plan (``deferred``), so that a view shows it complete at once, even among many, and its
first use fills it (``fill/fills.py``). The check adds no songs itself.

After its albums, a run takes out the stand-ins of completed albums whose tracks the
owner now has in them (``Fills.owned_stand_ins``: a filled album with more songs than
Shijhon's records give it is looked at, once for each number of songs), then reads the
track lists of some releases already in the library again (``fill.track_lists``: tracks the
catalog added since and lengths it corrected, nothing else), in the same pace - unless
that is switched off.
"""

from __future__ import annotations

import logging
from collections import Counter

import anyio

from shijhon.fill.fills import Decision, Fills
from shijhon.fill.track_lists import TrackLists
from shijhon.matching.matcher import Matcher
from shijhon.navidrome.client import NavidromeError, NavidromeService

log = logging.getLogger(__name__)
PROGRESS_EVERY = 100  # albums between progress lines
COMPLETE_READS = 50  # albums found complete a run reads again at most (to see their songs)
RETRY_SECONDS = 300.0  # after a run Navidrome stopped
NAME = "background check"  # in the log


class LibraryPass:
    def __init__(
        self,
        fills: Fills,
        navidrome: NavidromeService,
        matcher: Matcher,
        *,
        start_seconds: float = 60.0,
        interval_seconds: float = 6 * 3600.0,
        pause_seconds: float = 5.0,
        track_lists: TrackLists | None = None,
    ) -> None:
        self.fills = fills
        self.navidrome = navidrome
        self.matcher = matcher  # on a paced catalog
        self.start_seconds = start_seconds
        self.interval_seconds = interval_seconds
        self.pause = pause_seconds  # after each track list change written
        self.progress: tuple[int, int] = (0, 0)  # albums done, albums to look at
        self.running = False  # a run is under way (its progress above)
        self.last: dict[str, int] = {}  # the outcomes of the last run
        # Added releases' track lists, read again after a run's albums (None: not built).
        self.track_lists = track_lists
        # The last run's list of albums, with their numbers of songs (for the stand-ins).
        self._albums: list[tuple[str, int, int | None]] = []

    async def run(self) -> None:
        """For the application's lifetime: a run after the start delay, then one every
        interval."""
        await anyio.sleep(self.start_seconds)
        while True:
            try:
                done = await self.run_once()
            except Exception as exc:  # the next run tries again
                log.warning("%s failed: %s", NAME, type(exc).__name__)
                done = None
            await anyio.sleep(self.interval_seconds if done is not None else RETRY_SECONDS)

    async def run_once(self) -> dict[str, int] | None:
        """One run over the library; the number of albums of each outcome, or None when
        Navidrome stopped it. ``running`` says so meanwhile."""
        self.running = True
        try:
            done = await self._run_once()
            if done is not None:
                await self._stand_ins()
                await self._track_lists()
            return done
        finally:
            self.running = False

    async def _stand_ins(self) -> None:
        """The run's next part: the stand-ins of filled albums whose tracks the owner now has
        in them taken out (never in the albums' way: a failure is logged, and the next run
        looks again)."""
        try:
            due = await self.fills.stand_ins_due(self._albums)
        except Exception as exc:
            log.warning("stand-ins: not looked at: %s", type(exc).__name__)
            return
        for album_id, songs in due:
            await self.fills.wait_idle()  # opened and shown albums first
            try:
                await self.fills.owned_stand_ins(album_id, songs=songs)
            except Exception as exc:  # the next album still gets its turn
                log.warning("stand-ins: album %s not looked at: %s", album_id, type(exc).__name__)

    async def _track_lists(self) -> None:
        """The run's last part: track lists that are due (never in the albums' way: a
        failure is logged and the next run tries again)."""
        if self.track_lists is None:
            return
        try:
            await self.track_lists.run(run_seconds=self.interval_seconds, pause_seconds=self.pause)
        except Exception as exc:
            log.warning("track lists: the run failed: %s", type(exc).__name__)

    async def _run_once(self) -> dict[str, int] | None:
        self.progress = (0, 0)  # this run's, not the last one's
        await self.fills.wait_idle()  # e.g. a rest of the catalog
        self.fills.complete_reads = COMPLETE_READS
        try:
            albums = self._albums = await self.navidrome.album_counts()
            todo = [a for a, songs, _ in albums if await self.fills.due(a, songs=songs)]
        except NavidromeError as exc:
            log.warning("%s: Navidrome unavailable (%s); trying again later", NAME, exc)
            return None
        if not todo:  # one line a run: the check is alive
            log.info("%s: nothing to do (%d albums, all checked)", NAME, len(albums))
            return {}
        log.info("%s: %d of %d albums to look at", NAME, len(todo), len(albums))
        self.progress = (0, len(todo))
        counts: Counter[str] = Counter()
        for index, album_id in enumerate(todo, 1):
            try:
                decision = await self._one(album_id)
            except NavidromeError as exc:
                log.warning("%s stopped: Navidrome unavailable (%s)", NAME, exc)
                return None
            except Exception as exc:  # the next album still gets its turn
                log.warning("%s: an album failed: %s", NAME, type(exc).__name__)
                counts["failed"] += 1
                continue
            counts[decision.outcome if decision is not None else "skipped"] += 1
            self.progress = (index, len(todo))
            if index % PROGRESS_EVERY == 0 and index < len(todo):
                log.info("%s: %d of %d albums looked at", NAME, index, len(todo))
        self.last = dict(counts)
        log.info(
            "%s done: %d album(s) completed, %d complete already, %d not completed,"
            " %d needing a look, %d failed",
            NAME,
            counts["deferred"],
            counts["complete"],
            counts["none"],
            counts["review"],
            counts["failed"],
        )
        return self.last

    async def _one(self, album_id: str) -> Decision | None:
        """One album, once no opened or shown album waits and the catalog does not rest
        (a rest that began just before the album's turn is waited for too)."""
        while True:
            await self.fills.wait_idle()
            decision = await self.fills.fill(
                album_id, matcher=self.matcher, navidrome_errors=False, background=True
            )
            if decision is not None or not self.fills.resting:
                return decision
